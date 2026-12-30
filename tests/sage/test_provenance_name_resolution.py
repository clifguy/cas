"""A principal filters by display name and enumerates through facets (CAS-ADR-056).

A ``created_by`` or ``last_modified_by`` filter value matches its key exactly,
and also every key whose *latest* display-name snapshot in the vault equals it
case-insensitively. The filter always executes on keys; the resolution is
reported in ``hints.provenance_resolution``, a name matching several keys
matches all of them, and a value that is neither a key nor any latest name
names the nearest display names. The six provenance fields are opt-in facet
fields, and a principal facet row labels each key with its latest name.

Anti-coincidental-pass discipline:

* Alice writes under her former name and is then renamed on a write to another
  document, so matching the stored snapshot, rather than the latest name,
  returns only the renamed write and fails; matching any historical name
  returns her documents for the former name and fails.
* The ambiguity principal's name differs from alice's latest only in case, so
  first-match-wins or case-sensitive resolution fails.
* Every resolving query runs with a non-matching document in the vault.
* A client name never equals a display name, so resolution applied to the
  client fields shows as a resolution hint.
* The facet label test slices to a document written under the former name, so
  labels read from the slice or from the stored snapshot fail.
* Every test of an unnamed write first shows that the write moved
  ``updated_at`` past the newer named write, so one that moved nothing fails
  rather than passing.
* A named write that also creates a document or an edge would name its writer
  through the new record alone, so the time kept on the modified row is checked
  as well as the name.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone

import pytest

from sage.adapters.content_store_postgres import PostgresContentStore
from sage.adapters.interfaces import Chunk
from sage.auth import AuthenticatedPrincipal
from sage.config import SageCoreConfig, StackAuthConfig, VaultConfig
from sage.models.enums import EdgeType, PipelineStatus, SourceType
from sage.models.schemas import AssertedAgent, Document, IngestRequest
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import pool_from_conninfo
from tests.helpers.pipeline_wait import drain_abstraction_queue, drain_vaults
from tests.helpers.write_attribution import (
    VAULT,
    client,
    decode_rpc_envelope,
    install_stub,
    mcp_call,
    mcp_running,
    running_app,
    seed,
)
from tests.sage.conftest import stored_test_edge
from tests.sage.test_open_vault_locks import _open, _private_schema

_OWNER = "owner-o"
_TID = "tid-1"
_ALICE = f"{_TID}:oid-a"
_ALICE2 = f"{_TID}:oid-a2"
_MALLORY = f"{_TID}:oid-m"
_BOB = f"{_TID}:oid-b"
_SVC = "app:ci-cid"
_ALICE_OLD = "alice@example.org"
_ALICE_NEW = "alice.new@example.org"
_ALICE2_NAME = "Alice.New@example.org"

_CLIENT_NAMES = {"bff-cid": "cas-app", "mcp-cid": "mcp-connector", "ci-cid": "ci"}
_CLAUDE_UA = "claude-code/2.1.271"

_PROVENANCE_FIELDS = (
    "created_by",
    "last_modified_by",
    "created_client",
    "last_modified_client",
    "created_agent",
    "last_modified_agent",
)
# A literal, not the implementation's constant: a drifted constant must not
# re-shape the expectation it is tested by.
_DEFAULT_FACET_FIELDS = ["doc_type", "lifecycle_status", "source_type", "pipeline_status", "tags"]


def _delegated(username: str | None, oid: str) -> AuthenticatedPrincipal:
    claims = {"scp": "Sage.Access", "tid": _TID, "oid": oid, "sub": f"sub-{oid}", "azp": "mcp-cid"}
    if username is not None:
        claims["preferred_username"] = username
    return AuthenticatedPrincipal(
        subject=f"sub-{oid}", scopes=frozenset({"Sage.Access"}), claims=claims
    )


_PRINCIPALS = {
    "alice-old": _delegated(_ALICE_OLD, "oid-a"),
    "alice-new": _delegated(_ALICE_NEW, "oid-a"),
    "alice2": _delegated(_ALICE2_NAME, "oid-a2"),
    "bob": _delegated(None, "oid-b"),
    # A display name that spells another principal's key.
    "mallory": _delegated(_BOB, "oid-m"),
    "svc": AuthenticatedPrincipal(
        subject="sub-s",
        roles=frozenset({"Sage.Access"}),
        claims={"roles": ["Sage.Access"], "azp": "ci-cid", "oid": "oid-s", "sub": "sub-s"},
    ),
}
_ENABLED = SageCoreConfig(
    auth=StackAuthConfig(
        enabled=True, tenant_id="tid", audience="api://sage", client_names=_CLIENT_NAMES
    )
)


@pytest.fixture
def owned_config(minimal_vault_config_dict) -> VaultConfig:
    config = dict(minimal_vault_config_dict)
    config["vault"] = {**config["vault"], "owner": _OWNER}
    return VaultConfig.model_validate(config)


@pytest.fixture
async def auth_app(owned_config, monkeypatch) -> AsyncIterator[object]:
    install_stub(monkeypatch, _PRINCIPALS)
    async with running_app(owned_config, _ENABLED) as app:
        yield app


async def _ingest(app, token: str, tmp_vault_dir, name: str) -> str:
    source = seed(tmp_vault_dir, name)
    async with client(app, token, _CLAUDE_UA) as c:
        resp = await c.post(
            f"/sage_vaults/{VAULT}/documents", json={"source": source, "source_type": "markdown"}
        )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["document"]["id"]


async def _processed(app) -> None:
    """Wait until every document is indexed, which only a passage search needs."""
    await drain_vaults(app.state.vault_registry, [VAULT])


async def _retitle(app, token: str, doc_id: str) -> None:
    async with client(app, token, _CLAUDE_UA) as c:
        resp = await c.post(
            f"/sage_vaults/{VAULT}/metadata",
            json={"items": [{"document_id": doc_id, "title": f"Retitled {uuid.uuid4().hex[:6]}"}]},
        )
    assert resp.status_code == 200, resp.text


async def _search(app, surface: str, body: dict) -> dict:
    if surface == "rest":
        async with client(app, "svc") as c:
            resp = await c.post(f"/sage_vaults/{VAULT}/discover", json=body)
        assert resp.status_code == 200, resp.text
        return resp.json()
    async with mcp_running(app):
        return await mcp_call(app, "svc", "search", {"vault_id": VAULT, **body})


def _ids(response: dict) -> set[str]:
    return {hit["document"]["id"] for hit in response["results"]}


def _resolution(response: dict) -> dict | None:
    return (response.get("hints") or {}).get("provenance_resolution")


async def _renamed_alice(app, tmp_vault_dir) -> dict[str, str]:
    """Alice writes under her former name, bob writes, then alice is renamed elsewhere."""
    old = await _ingest(app, "alice-old", tmp_vault_dir, "old.md")
    other = await _ingest(app, "bob", tmp_vault_dir, "bob.md")
    renamed = await _ingest(app, "alice-new", tmp_vault_dir, "new.md")
    return {"old": old, "other": other, "renamed": renamed}


_SURFACES = pytest.mark.parametrize("surface", ["rest", "mcp"])


# --------------------------------------------------------------------------
# Store: latest display name per key, key tuples, provenance facets
# --------------------------------------------------------------------------


def _doc(doc_id: str, at: datetime, **fields) -> Document:
    base = {
        "id": doc_id,
        "title": f"Doc {doc_id}",
        "source_type": SourceType.MARKDOWN,
        "source_path": f"test/{doc_id}.md",
        "lifecycle_status": "active",
        "source_content_hash": "sha256:" + uuid.uuid5(uuid.NAMESPACE_OID, doc_id).hex * 2,
        "adapter_version": "0.1.0",
        "created_by": "testuser",
        "created_at": at,
        "last_modified_by": "testuser",
        "updated_at": at,
        "projected_at": at,
        "pipeline_status": PipelineStatus.ABSTRACTION_COMPLETE,
    }
    return Document(**{**base, **fields})


_T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _at(minutes: int) -> datetime:
    return _T0 + timedelta(minutes=minutes)


async def test_t1_latest_principal_names_takes_the_newest_named_write(graph_store) -> None:
    await graph_store.insert_document(
        _doc(
            "0000abcd_d_a",
            _at(1),
            created_by=_ALICE,
            created_by_name="name-1",
            last_modified_by=_ALICE,
            last_modified_by_name="name-1",
        )
    )
    await graph_store.insert_document(
        _doc(
            "0000abcd_d_b",
            _at(2),
            created_by=_BOB,
            last_modified_by=_ALICE,
            last_modified_by_name="name-2",
            updated_at=_at(3),
        )
    )
    await graph_store.insert_document(
        _doc("0000abcd_d_s", _at(4), created_by=_SVC, last_modified_by=_SVC)
    )
    # An edge is a write too: its later snapshot wins over both documents.
    await graph_store.insert_edge(
        stored_test_edge(
            id=str(uuid.uuid4()),
            source_id="0000abcd_d_a",
            target_id="0000abcd_d_b",
            edge_type=EdgeType.REFERENCES,
            created_at=_at(5),
            created_by=_ALICE,
            created_by_name="name-3",
        )
    )

    names = await graph_store.latest_principal_names()

    assert names[_ALICE] == "name-3"
    assert names[_BOB] is None
    assert names[_SVC] is None


async def test_t2_an_unnamed_later_write_does_not_erase_a_name(graph_store) -> None:
    await graph_store.insert_document(
        _doc(
            "0000abcd_d_1",
            _at(1),
            created_by=_ALICE,
            created_by_name=_ALICE_OLD,
            last_modified_by=_ALICE,
            last_modified_by_name=_ALICE_OLD,
        )
    )
    await graph_store.insert_document(
        _doc("0000abcd_d_2", _at(9), created_by=_ALICE, last_modified_by=_ALICE)
    )

    assert (await graph_store.latest_principal_names())[_ALICE] == _ALICE_OLD


async def test_t3_the_provenance_predicate_accepts_a_key_tuple(graph_store) -> None:
    for doc_id, key in (("0000abcd_d_a", _ALICE), ("0000abcd_d_b", _BOB), ("0000abcd_d_s", _SVC)):
        await graph_store.insert_document(
            _doc(doc_id, _at(1), created_by=key, last_modified_by=key)
        )

    async def found(value) -> set[str]:
        docs, _ = await graph_store.query_documents(
            filters={"provenance": {"created_by": value}}, limit=100
        )
        return {d.id for d in docs}

    assert await found((_ALICE, _BOB)) == {"0000abcd_d_a", "0000abcd_d_b"}
    assert await found(_SVC) == {"0000abcd_d_s"}
    assert await found(("no-such-key",)) == set()


async def test_t4_provenance_facet_fields_count_keys_clients_and_agent_names(graph_store) -> None:
    agent = AssertedAgent(name="claude-code", source="parameter")
    await graph_store.insert_document(
        _doc(
            "0000abcd_d_1",
            _at(1),
            created_by=_ALICE,
            last_modified_by=_BOB,
            created_client="cas-app",
            last_modified_client="ci",
            created_agent=agent,
        )
    )
    await graph_store.insert_document(
        _doc(
            "0000abcd_d_2",
            _at(2),
            created_by=_ALICE,
            last_modified_by=_ALICE,
            created_client="cas-app",
            created_agent=agent,
        )
    )
    await graph_store.insert_document(
        _doc("0000abcd_d_3", _at(3), created_by=_BOB, last_modified_by=_BOB, created_client="ci")
    )

    facets, total = await graph_store.query_document_facets(fields=list(_PROVENANCE_FIELDS))

    assert total == 3
    assert facets["created_by"].values == {_ALICE: 2, _BOB: 1}
    assert facets["last_modified_by"].values == {_BOB: 2, _ALICE: 1}
    assert facets["created_client"].values == {"cas-app": 2, "ci": 1}
    assert facets["last_modified_client"].values == {"ci": 1}
    # Keyed by the agent's name, not its stored JSON; a null agent is not counted.
    assert facets["created_agent"].values == {"claude-code": 2}
    assert facets["last_modified_agent"].values == {}
    assert facets["last_modified_agent"].total_distinct == 0

    capped, _ = await graph_store.query_document_facets(fields=["created_by"], value_limit=1)
    assert capped["created_by"].values == {_ALICE: 2}
    assert capped["created_by"].total_distinct == 2


# --------------------------------------------------------------------------
# Service: name resolution on both surfaces
# --------------------------------------------------------------------------


@_SURFACES
@pytest.mark.parametrize(
    "search_mode",
    [
        {"mode": "catalog"},
        {"mode": "keyword", "query": "Body"},
        {"mode": "semantic", "query": "Body"},
    ],
    ids=["catalog", "keyword", "semantic"],
)
async def test_t5_a_latest_name_resolves_to_the_key_and_finds_former_name_writes(
    auth_app, tmp_vault_dir, surface, search_mode
) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    if "query" in search_mode:
        await _processed(auth_app)

    body = {
        **search_mode,
        "limit": 100,
        "filters": {"provenance": {"created_by": "ALICE.new@example.org"}},
    }
    response = await _search(auth_app, surface, body)

    assert _ids(response) == {docs["old"], docs["renamed"]}
    resolution = _resolution(response)["created_by"]
    assert resolution["value"] == "ALICE.new@example.org"
    assert resolution["keys"] == [_ALICE]
    assert "ambiguous" not in resolution


@_SURFACES
async def test_t6_a_former_name_does_not_resolve(auth_app, tmp_vault_dir, surface) -> None:
    await _renamed_alice(auth_app, tmp_vault_dir)

    body = {"mode": "catalog", "filters": {"provenance": {"created_by": _ALICE_OLD}}}
    response = await _search(auth_app, surface, body)

    assert _ids(response) == set()
    resolution = _resolution(response)["created_by"]
    assert resolution["keys"] == []
    assert _ALICE_NEW in resolution["nearest_names"]


@_SURFACES
async def test_t7_an_ambiguous_name_matches_every_key(auth_app, tmp_vault_dir, surface) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    twin = await _ingest(auth_app, "alice2", tmp_vault_dir, "twin.md")

    body = {"mode": "catalog", "limit": 100, "filters": {"provenance": {"created_by": _ALICE_NEW}}}
    response = await _search(auth_app, surface, body)

    assert _ids(response) == {docs["old"], docs["renamed"], twin}
    resolution = _resolution(response)["created_by"]
    assert resolution["keys"] == sorted([_ALICE, _ALICE2])
    assert resolution["ambiguous"] is True
    (warning,) = [w for w in response["hints"]["warnings"] if _ALICE_NEW in w]
    assert "Filter by one key" in warning


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "catalog", "limit": 100},
        {"mode": "keyword", "query": "Body", "limit": 100},
        {"mode": "semantic", "query": "Body", "limit": 100},
        {"target": "facets"},
    ],
    ids=["catalog", "keyword", "semantic", "facets"],
)
async def test_t8_a_key_filters_exactly_and_reports_no_resolution(
    auth_app, tmp_vault_dir, body
) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    if "query" in body:
        await _processed(auth_app)

    response = await _search(
        auth_app, "rest", {**body, "filters": {"provenance": {"created_by": _ALICE}}}
    )

    assert _resolution(response) is None
    if body.get("target") == "facets":
        assert response["total_available"] == 2
    else:
        assert _ids(response) == {docs["old"], docs["renamed"]}


async def test_t8b_a_value_that_is_a_key_and_a_name_matches_both(auth_app, tmp_vault_dir) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    spoof = await _ingest(auth_app, "mallory", tmp_vault_dir, "spoof.md")

    response = await _search(
        auth_app,
        "rest",
        {"mode": "catalog", "limit": 100, "filters": {"provenance": {"created_by": _BOB}}},
    )

    # The key is never displaced by a name: bob's own write is still found.
    assert _ids(response) == {docs["other"], spoof}
    resolution = _resolution(response)["created_by"]
    assert resolution["keys"] == sorted([_BOB, _MALLORY])
    assert resolution["ambiguous"] is True
    # The caller already filtered by one key, so the advisory explains the
    # widening rather than advising a narrowing it has already done.
    (warning,) = [w for w in response["hints"]["warnings"] if _BOB in w]
    assert _MALLORY in warning
    assert "Filter by one key" not in warning


@_SURFACES
async def test_t9_an_unknown_value_names_the_nearest_display_names(
    auth_app, tmp_vault_dir, surface
) -> None:
    await _renamed_alice(auth_app, tmp_vault_dir)

    body = {"mode": "catalog", "filters": {"provenance": {"created_by": "alice.nwe@example.org"}}}
    response = await _search(auth_app, surface, body)

    assert _ids(response) == set()
    resolution = _resolution(response)["created_by"]
    assert resolution["keys"] == []
    assert 1 <= len(resolution["nearest_names"]) <= 3
    assert resolution["nearest_names"][0] == _ALICE_NEW
    assert any("alice.nwe@example.org" in w for w in response["hints"]["warnings"])


async def test_t10_last_modified_by_resolves_and_client_fields_never_do(
    auth_app, tmp_vault_dir
) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    await _retitle(auth_app, "alice-new", docs["other"])

    modified = await _search(
        auth_app,
        "rest",
        {
            "mode": "catalog",
            "limit": 100,
            "filters": {"provenance": {"last_modified_by": _ALICE_NEW}},
        },
    )
    assert _ids(modified) == {docs["old"], docs["renamed"], docs["other"]}
    assert _resolution(modified)["last_modified_by"]["keys"] == [_ALICE]

    by_client = await _search(
        auth_app,
        "rest",
        {"mode": "catalog", "filters": {"provenance": {"created_client": _ALICE_NEW}}},
    )
    assert _ids(by_client) == set()
    assert _resolution(by_client) is None


@_SURFACES
async def test_t11_a_name_narrows_the_facet_slice(auth_app, tmp_vault_dir, surface) -> None:
    await _renamed_alice(auth_app, tmp_vault_dir)

    body = {"target": "facets", "filters": {"provenance": {"created_by": _ALICE_NEW}}}
    response = await _search(auth_app, surface, body)

    assert response["total_available"] == 2
    assert _resolution(response)["created_by"]["keys"] == [_ALICE]


# --------------------------------------------------------------------------
# Facets: provenance fields, labels, opt-in
# --------------------------------------------------------------------------


@_SURFACES
async def test_t12_principal_facet_rows_label_each_key_with_its_latest_name(
    auth_app, tmp_vault_dir, surface
) -> None:
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    svc = await _ingest(auth_app, "svc", tmp_vault_dir, "svc.md")

    # Sliced to the documents written under alice's former name and by
    # principals with no name, so the latest name exists only outside it.
    body = {
        "target": "facets",
        "facet_fields": ["created_by", "last_modified_by", "created_agent"],
        "filters": {"document_ids": [docs["old"], docs["other"], svc]},
    }
    response = await _search(auth_app, surface, body)

    rows = {row["field"]: row for row in response["results"]}
    assert list(rows) == ["created_by", "last_modified_by", "created_agent"]
    assert rows["created_by"]["values"] == {_ALICE: 1, _BOB: 1, _SVC: 1}
    assert rows["created_by"]["labels"] == {_ALICE: _ALICE_NEW, _BOB: _BOB, _SVC: _SVC}
    assert rows["last_modified_by"]["labels"][_ALICE] == _ALICE_NEW
    assert rows["created_agent"]["values"] == {"claude-code": 3}
    assert "labels" not in rows["created_agent"]


@_SURFACES
async def test_t13_the_default_facet_set_is_unchanged(auth_app, tmp_vault_dir, surface) -> None:
    await _renamed_alice(auth_app, tmp_vault_dir)

    response = await _search(auth_app, surface, {"target": "facets"})

    assert [row["field"] for row in response["results"]] == _DEFAULT_FACET_FIELDS
    assert all(set(row) == {"field", "values", "total_distinct"} for row in response["results"])


async def test_t14_the_search_description_states_both_paths(auth_app) -> None:
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    async with mcp_running(auth_app), client(auth_app, "svc") as c:
        resp = await c.post("/mcp", json=request)

    tools = {t["name"]: t for t in decode_rpc_envelope(resp)["result"]["tools"]}
    description = tools["search"]["description"]
    assert "display name" in description
    assert "facet_fields" in description
    assert "created_by" in description
    assert "last_modified_by" in description


# --------------------------------------------------------------------------
# Order: names follow the time of the named write, not of later processing
# --------------------------------------------------------------------------


async def _times(store, doc_id: str) -> tuple[datetime | None, datetime]:
    """When the stored writer wrote, if kept apart, and when the row last changed."""
    row = await store._fetch_one(
        "SELECT last_modified_at, updated_at FROM documents WHERE id = %s", (doc_id,)
    )
    named = row["last_modified_at"]
    return (
        None if named is None else datetime.fromisoformat(named),
        datetime.fromisoformat(row["updated_at"]),
    )


async def _updated_at(store, doc_id: str) -> datetime:
    return (await store.get_document(doc_id)).updated_at


class _Surface:
    """One client surface, so a test makes every call through the same one."""

    def __init__(self, app, name: str) -> None:
        self.app, self.name = app, name

    async def ingest(self, token: str, source: str) -> str:
        body = {"source": source, "source_type": "markdown"}
        if self.name == "mcp":
            result = await mcp_call(self.app, token, "ingest_document", {"vault_id": VAULT, **body})
            return result["id"]
        return (await self._post(token, "/documents", body))["document"]["id"]

    async def recompute(self, token: str, doc_id: str) -> None:
        if self.name == "mcp":
            result = await mcp_call(
                self.app, token, "recompute_pipeline", {"vault_id": VAULT, "document_id": doc_id}
            )
            assert "error" not in result, result
            return
        await self._post(token, f"/documents/{doc_id}/recompute-pipeline", None)

    async def search(self, body: dict) -> dict:
        if self.name == "mcp":
            return await mcp_call(self.app, "svc", "search", {"vault_id": VAULT, **body})
        return await self._post("svc", "/discover", body)

    async def _post(self, token: str, path: str, body: dict | None) -> dict:
        async with client(self.app, token, _CLAUDE_UA) as c:
            resp = await c.post(f"/sage_vaults/{VAULT}{path}", json=body)
        assert resp.is_success, resp.text
        return resp.json()


async def _assert_resolves_to_the_current_name(surface: _Surface, found: set[str]) -> None:
    def by_name(name: str) -> dict:
        return {
            "mode": "catalog",
            "limit": 100,
            "filters": {"provenance": {"created_by": name}},
        }

    assert _ids(await surface.search(by_name(_ALICE_NEW))) == found
    assert _ids(await surface.search(by_name(_ALICE_OLD))) == set()
    facets = await surface.search({"target": "facets", "facet_fields": ["created_by"]})
    (row,) = facets["results"]
    assert row["labels"][_ALICE] == _ALICE_NEW


@_SURFACES
async def test_t15_recomputing_an_old_document_does_not_bring_back_a_former_name(
    auth_app, tmp_vault_dir, surface
) -> None:
    store = auth_app.state.vault_registry[VAULT].graph_store
    async with AsyncExitStack() as stack:
        if surface == "mcp":
            await stack.enter_async_context(mcp_running(auth_app))
        calls = _Surface(auth_app, surface)
        old = await calls.ingest("alice-old", seed(tmp_vault_dir, "old.md"))
        renamed = await calls.ingest("alice-new", seed(tmp_vault_dir, "new.md"))
        await _processed(auth_app)

        await calls.recompute("svc", old)
        await _processed(auth_app)

        assert await _updated_at(store, old) > await _updated_at(store, renamed)
        await _assert_resolves_to_the_current_name(calls, {old, renamed})


@_SURFACES
async def test_t16_a_rename_during_processing_outlasts_the_processing(
    auth_app, tmp_vault_dir, monkeypatch, surface
) -> None:
    services = auth_app.state.vault_registry[VAULT]
    store = services.graph_store
    entered, release = asyncio.Event(), asyncio.Event()
    async with AsyncExitStack() as stack:
        if surface == "mcp":
            await stack.enter_async_context(mcp_running(auth_app))
        calls = _Surface(auth_app, surface)
        other = await calls.ingest("bob", seed(tmp_vault_dir, "bob.md"))
        await _processed(auth_app)

        embed = services.ingestion_service._embed_chunks

        async def held(*args, **kwargs):
            entered.set()
            await release.wait()
            return await embed(*args, **kwargs)

        monkeypatch.setattr(services.ingestion_service, "_embed_chunks", held)
        try:
            old = await calls.ingest("alice-old", seed(tmp_vault_dir, "old.md"))
            await asyncio.wait_for(entered.wait(), 10)
            # The rename shows on a finished document, so nothing is processed
            # after ``old`` that could move the newer name's time as well.
            await _retitle(auth_app, "alice-new", other)
            assert await _updated_at(store, old) < await _updated_at(store, other)
        finally:
            release.set()
        await _processed(auth_app)

        assert await _updated_at(store, old) > await _updated_at(store, other)
        await _assert_resolves_to_the_current_name(calls, {old})


async def _recompute(service, content, doc_id: str) -> None:
    await service.recompute_pipeline(doc_id)
    await drain_abstraction_queue(service)


async def _reabstract(service, content, doc_id: str) -> None:
    await service.reabstract(doc_id)
    await drain_abstraction_queue(service)


async def _stamp_status(service, content, doc_id: str) -> None:
    attempt = (await service._store.get_document(doc_id)).processing_coverage.attempt
    await service._stamp_pipeline_status(
        doc_id, PipelineStatus.FAILED, {"pipeline_error": "x"}, expected_attempt=attempt
    )


async def _stamp_status_unfenced(service, content, doc_id: str) -> None:
    await service._stamp_pipeline_status(doc_id, PipelineStatus.ABSTRACTION_COMPLETE)


async def _under_way(service, doc_id: str) -> None:
    """Leave the document mid-processing without moving ``updated_at``."""
    await service._store.update_document(
        doc_id,
        {"pipeline_status": PipelineStatus.ABSTRACTION_IN_PROGRESS.value},
        advance_version=False,
    )


async def _settle_interrupted(service, content, doc_id: str) -> None:
    await _under_way(service, doc_id)
    await service._restamp_interrupted({doc_id: None})


async def _rewrite_artifacts(service, content, doc_id: str) -> None:
    await _under_way(service, doc_id)
    await content.index_chunks(
        doc_id, [Chunk(document_id=doc_id, heading_path="H", content="again", chunk_index=0)]
    )


async def _publish_abstract(service, content, doc_id: str) -> None:
    await service.update_semantic_abstract(doc_id, "A replacement abstract.")


async def _unnamed_sql(service, content, doc_id: str) -> None:
    """A write nobody has written yet, which knows nothing of names."""
    async with service._store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET updated_at = %s WHERE id = %s",
            (datetime.now(timezone.utc).isoformat(), doc_id),
        )


@pytest.mark.parametrize(
    "write",
    [
        _recompute,
        _reabstract,
        _stamp_status,
        _stamp_status_unfenced,
        _settle_interrupted,
        _rewrite_artifacts,
        _publish_abstract,
        _unnamed_sql,
    ],
)
async def test_t17_a_write_without_a_writer_keeps_the_time_of_the_named_write(
    ingestion_service, pg_pool, tmp_vault_dir, write
) -> None:
    service, store = ingestion_service, ingestion_service._store
    content = service._content_store = PostgresContentStore(pg_pool)
    source = tmp_vault_dir / "old.md"
    source.write_text("# Old\n\nBody.")
    doc_id = (await service.ingest(IngestRequest(source=str(source)))).document.id
    await drain_abstraction_queue(service)

    async def named(name: str) -> datetime:
        at = datetime.now(timezone.utc)
        updates = {"last_modified_by": _ALICE, "last_modified_by_name": name}
        target = doc_id if name == _ALICE_OLD else "0000abcd_d_new"
        await store.update_document(target, {**updates, "updated_at": at.isoformat()})
        return at

    await store.insert_document(_doc("0000abcd_d_new", _T0))
    written = await named(_ALICE_OLD)
    renamed = await named(_ALICE_NEW)
    assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW

    # As on a new row, or one from before the column: no time is kept yet.
    async with store._pool.connection() as conn:
        await conn.execute("UPDATE documents SET last_modified_at = NULL WHERE id = %s", (doc_id,))

    # Twice, because the second finds the time already kept.
    for _ in range(2):
        before = await _updated_at(store, doc_id)
        await write(service, content, doc_id)
        assert await _updated_at(store, doc_id) > max(before, renamed), "control: it moved"

    assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW
    assert (await _times(store, doc_id))[0] == written


_NAMED_WRITES = {
    "force-reingest": lambda old, other: (
        "/documents",
        {"source": "old.md", "source_type": "markdown", "force": True},
    ),
    "metadata": lambda old, other: (
        "/metadata",
        {"items": [{"document_id": old, "title": "Retitled"}]},
    ),
    "lifecycle": lambda old, other: (
        "/lifecycles",
        {"items": [{"document_id": old, "action": "complete"}]},
    ),
    "lifecycle-supersede": lambda old, other: (
        "/lifecycles",
        {"items": [{"document_id": old, "action": "supersede", "successor_id": other}]},
    ),
    "ingest-supersede": lambda old, other: (
        "/documents",
        {"source": "next.md", "source_type": "markdown", "predecessor_id": old},
    ),
    "new-document": lambda old, other: (
        "/documents",
        {"source": "next.md", "source_type": "markdown"},
    ),
}


@pytest.mark.parametrize("write", _NAMED_WRITES)
async def test_t18_a_later_named_write_still_sets_the_latest_name(
    auth_app, tmp_vault_dir, write
) -> None:
    """Alice's name goes back to the former one, on a document processed since."""
    store = auth_app.state.vault_registry[VAULT].graph_store
    docs = await _renamed_alice(auth_app, tmp_vault_dir)
    await _processed(auth_app)
    calls = _Surface(auth_app, "rest")
    assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW
    kept, _ = await _times(store, docs["old"])
    assert kept is not None, "control: the time is already kept apart"

    seed(tmp_vault_dir, "next.md")
    began = datetime.now(timezone.utc)
    path, body = _NAMED_WRITES[write](docs["old"], docs["other"])
    result = await calls._post("alice-old", path, body)
    assert not result.get("failure_count"), result
    await _processed(auth_app)

    assert (await store.latest_principal_names())[_ALICE] == _ALICE_OLD
    named, _ = await _times(store, docs["old"])
    assert (named == kept) if write == "new-document" else (named >= began)


async def test_t18b_a_named_write_nobody_has_written_yet_sets_the_latest_name(
    ingestion_service,
) -> None:
    """Plain SQL that knows nothing of the kept time, by the writer already stored."""
    store = ingestion_service._store
    row = {"last_modified_by": _ALICE, "last_modified_by_name": _ALICE_NEW}
    await store.insert_document(_doc("0000abcd_d_other", _at(2), **row))
    row["last_modified_by_name"] = _ALICE_OLD
    await store.insert_document(_doc("0000abcd_d_target", _at(1), **row))
    await store.update_document("0000abcd_d_target", {"updated_at": _at(3).isoformat()})
    assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW

    async with store._pool.connection() as conn:
        await conn.execute(
            "UPDATE documents SET last_modified_by = %s, updated_at = %s WHERE id = %s",
            (_ALICE, _at(4).isoformat(), "0000abcd_d_target"),
        )

    assert (await store.latest_principal_names())[_ALICE] == _ALICE_OLD
    assert await _times(store, "0000abcd_d_target") == (_at(4), _at(4))


async def test_t19_a_vault_from_before_the_time_was_kept_opens_and_keeps_its_order(
    pg_dsn,
) -> None:
    """No step beyond opening it, and no order changed by opening it."""
    former = ("0000abcd_d_old", _at(1), _ALICE_OLD)
    current = ("0000abcd_d_new", _at(2), _ALICE_NEW)
    async with _private_schema(pg_dsn) as schema:
        pool = pool_from_conninfo(pg_dsn, search_path=f"{schema},public")
        await pool.open()
        try:
            store = PostgresGraphStore(pool)
            for doc_id, at, name in (former, current):
                await store.insert_document(
                    _doc(doc_id, at, last_modified_by=_ALICE, last_modified_by_name=name)
                )
            async with pool.connection() as conn:
                # Dropping the column takes no trigger with it unless the trigger
                # names the column, so both go by name.
                cursor = await conn.execute(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgrelid = 'documents'::regclass AND NOT tgisinternal"
                )
                for (name,) in await cursor.fetchall():
                    await conn.execute(f'DROP TRIGGER "{name}" ON documents CASCADE')
                await conn.execute("ALTER TABLE documents DROP COLUMN last_modified_at")

            await _open(pg_dsn, schema)

            assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW
            assert await _times(store, former[0]) == (None, former[1])
            await store.update_document(former[0], {"updated_at": _at(9).isoformat()})
            assert (await store.latest_principal_names())[_ALICE] == _ALICE_NEW
            assert await _times(store, former[0]) == (former[1], _at(9))
        finally:
            await pool.close()
