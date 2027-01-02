"""Recordings, answers and faults for the tests of the check itself.

Those tests use these recordings, not the ones under ``recordings/``, which change with
every call that is added. ``INVENTED`` is complete and needs no server: invented
answers let a fault be planted in a call. ``OWN_CALLS`` is a sequence to send to a
server, recorded anew by each test run from the code it tests.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from tests.replay.comparison import NUMBER_MARKS, RULES, Answer, Names
from tests.replay.replay import Played
from tests.replay.server import VERSION_3
from tests.replay.vault import VAULT

STARTED: Final = datetime(2001, 1, 1, tzinfo=UTC)


def invented_names() -> Names:
    """Names of a run that began at ``STARTED`` and is one hour old."""
    return Names(started=STARTED, clock=lambda: STARTED + timedelta(hours=1))


def invented_value(kind: str, label: str, *, secret: bool = False) -> str:
    """A value of ``kind`` that is always the same for the same label."""
    digest = hashlib.sha256(f"{kind} {label}".encode()).hexdigest()
    if kind == "time":
        later = STARTED + timedelta(microseconds=1 + int(digest[:7], 16))
        return later.replace(tzinfo=None).isoformat(timespec="microseconds")
    return {
        "document": digest[:8],
        "edge": f"11111111-2222-3333-4444-{digest[:12]}",
        "hash": digest,
        "reference": digest[:32],
        # A secret is longer than the id in front of it.
        "token": digest[:43] if secret else digest[:11],
        "build": "9.8.7" if label == "release" else "9.8.7+abcdef0",
        "place": f"/invented/{label.replace(' ', '-')}",
    }[kind]


_INVENTED_NUMBERS: Final = {int: 7, float: 0.5}


def _numbers(value: Any) -> Any:
    """Put a number of the right type where a recording holds only its type."""
    if isinstance(value, dict):
        return {k: _numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    if isinstance(value, str) and value in NUMBER_MARKS:
        return _INVENTED_NUMBERS[NUMBER_MARKS[value]]
    return value


def invented_play(recordings: Mapping[str, Mapping[str, Any]]) -> list[Played]:
    """An undamaged answer to every recording, in order, whatever it holds."""
    values, known = invented_names(), invented_names()
    for recording in recordings.values():
        text = str((recording["body"], recording.get("headers")))
        for m in sorted(RULES.mark.finditer(text), key=lambda m: m[0]):
            secret = text[m.start() - 1] == "."
            value = invented_value(m[1], m[2], secret=secret)
            values.bind(m[1], m[2], value)
            if not m[2].startswith("new "):
                known.bind(m[1], m[2], value)
    played: list[Played] = []
    for call, r in recordings.items():
        headers = values.fill(r.get("headers", {}))
        answer = Answer(r["status"], values.fill(_numbers(r["body"])), headers)
        played.append(Played(call, answer, known))
    return played


# --- recordings of their own ------------------------------------------------------

_ROOT: Final = f"/sage_vaults/{VAULT}"
_OPENING3: Final = "<document opening3>_opening_hours"
_STORED: Final = "<document store_version>_opening_hours"
_OK: Final = {"succeeded": True}
_REFUSED: Final = {"refused": "duplicate_content"}


def _rest(operation: str, method: str, path: str, **more: Any) -> dict[str, Any]:
    request = {"method": method, "path": f"{_ROOT}{path}", **more}
    return {"operation": operation, "expect": _OK, "request": request}


def _tool(tool: str, **arguments: Any) -> dict[str, Any]:
    request = {"mount": "/mcp", "tool": tool, "arguments": {"vault_id": VAULT, **arguments}}
    return {"operation": tool, "expect": _OK, "request": request}


_EDITION: Final = {"source": "<place files>/opening-hours-v4.md"}
_CALLS: Final[dict[str, dict[str, Any]]] = {
    "read_chain_rest": _rest("chain", "POST", "/chain", json={"document_id": _OPENING3}),
    "read_chain_mcp": _tool("chain", document_id=_OPENING3),
    "store_version": _rest(
        "ingest_document",
        "POST",
        "/documents",
        json={
            **_EDITION,
            "predecessor_id": _OPENING3,
            "metadata": {
                "title": "Opening hours",
                "version_label": "v4",
                "document_date": "2001-04-04",
            },
        },
    ),
    "refuse_rest": _rest("ingest_document", "POST", "/documents", json=_EDITION)
    | {"expect": _REFUSED},
    "refuse_mcp": _tool("ingest_document", **_EDITION) | {"expect": _REFUSED},
    "list_documents": _rest(
        "search",
        "POST",
        "/discover",
        json={"mode": "catalog", "limit": 100, "response_mode": "light"},
    ),
    "list_links": _rest(
        "search",
        "POST",
        "/discover",
        json={"mode": "catalog", "target": "edges", "limit": 100, "response_mode": "full"},
    ),
    "list_staged": _rest("list_staging_edges", "GET", "/staging-edges"),
    "read_replaced": _rest("get_document", "GET", f"/documents/{_OPENING3}"),
    "read_stored": _rest("get_document", "GET", f"/documents/{_STORED}"),
}
#: A sequence that reads, stores, is refused, and reads back what it stored.
OWN_CALLS: Final = {f"own/{n:02d}_{name}": call for n, (name, call) in enumerate(_CALLS.items(), 1)}


def _invented(call: dict[str, Any], body: Any, status: Any = 200, **more: Any) -> dict[str, Any]:
    return {**call, "recorded_from": VERSION_3, "status": status, "body": body, **more}


_META: Final = {"read_meta": {"server_build": "<build full>"}}
_CHAIN: Final = {
    "chain": [
        {"id": f"<document opening{n}>_opening_hours", "version_label": f"v{n}"} for n in (1, 2, 3)
    ],
    "is_linear": True,
    **_META,
}
_CONTENT: Final = _rest(
    "get_document_content", "GET", "/documents/<document opening1>_opening_hours/content"
)
_RECIPE: Final = _tool("ingest_document", source="/elsewhere/kite.md")
#: One complete recording of every form an answer can have.
INVENTED: Final[dict[str, dict[str, Any]]] = {
    "invented/01_read_chain_rest": _invented(_CALLS["read_chain_rest"], _CHAIN),
    "invented/02_read_chain_mcp": _invented(_CALLS["read_chain_mcp"], _CHAIN, "ok"),
    "invented/03_store_version": _invented(
        _CALLS["store_version"],
        {
            "document": {
                "id": _STORED,
                "title": "Opening hours",
                "created_at": "<time store_version.created_at>Z",
                "source_hash": "sha256:<hash file opening-hours-v4.md>",
            }
        },
        201,
    ),
    "invented/04_refuse_rest": _invented(
        _CALLS["refuse_rest"], {"code": "duplicate_content", "message": "Stored already"}, 409
    ),
    "invented/05_refuse_mcp": _invented(
        _CALLS["refuse_mcp"], {"error": "duplicate_content", "message": "Stored already"}, "ok"
    ),
    "invented/06_read_content": _invented(
        _CONTENT,
        {"content_type": "text/markdown; charset=utf-8", "text": "# Opening hours\n"},
        headers={"etag": '"<hash file opening-hours-v1.md>"', "x-content-type-options": "nosniff"},
    ),
    "invented/07_read_sizes": _invented(
        _rest("get_vault_stats", "GET", "/stats"), {"size": "<integer>", "parts": ["<number>", 3]}
    ),
    "invented/08_offer_upload": _invented(
        _RECIPE,
        {
            "token": "<token new offer_upload 1>.<token new offer_upload 2>",
            "transfer_id": "<token new offer_upload 1>",
            "expires_at": "<time new offer_upload 1>Z",
            "link": "<edge opening2 supersedes opening1.id>",
            "reference": "<reference new offer_upload 1>",
            "place": "<place database> at <place database host>",
        },
        "ok",
    ),
    "invented/09_read_events": _invented(
        _rest("recompute_deferred_vault_abstracts", "POST", "/maintenance/reabstract-deferred"),
        {"content_type": "text/event-stream; charset=utf-8", "events": [{"type": "summary"}]},
        headers={"cache-control": "no-cache"},
    ),
}


#: The claim on a document is held for a while after its final status is written.
CLAIM_HELD_LONGER: Final = """
import asyncio
from sage.services.ingestion import IngestionService
attempt = IngestionService._attempt_job
async def slow(self, job):
    done = await attempt(self, job)
    await asyncio.sleep(2)
    return done
IngestionService._attempt_job = slow
"""

#: The fourth edition never gets a final status, though its claim is released.
NEVER_FINAL: Final = """
from sage.services.ingestion import IngestionService
stamp = IngestionService._stamp_pipeline_status
async def forgetful(self, document_id, status, *args, **kwargs):
    document = await self._store.get_document(document_id)
    if document.version_label == "v4" and status.value == "abstraction_complete":
        return None
    return await stamp(self, document_id, status, *args, **kwargs)
IngestionService._stamp_pipeline_status = forgetful
"""

#: Storing the fourth edition deletes every link between versions.
LINKS_DELETED: Final = """
from sage.services.ingestion import IngestionService
stamp = IngestionService._stamp_pipeline_status
async def destroy(self, document_id, status, *args, **kwargs):
    document = await self._store.get_document(document_id)
    if document.version_label == "v4":
        await self._store._execute("DELETE FROM edges WHERE edge_type = 'supersedes'", ())
    return await stamp(self, document_id, status, *args, **kwargs)
IngestionService._stamp_pipeline_status = destroy
"""

#: The server loads another build than the checkout it runs.
OTHER_BUILD: Final = """
import sage.build_info as build
build.VERSION_WITH_BUILD = "3.20.0+0000000"
"""

#: Only the answers name another build; what the process says of itself is right.
OTHER_BUILD_IN_ANSWERS: Final = """
import sage.build_info as build
right = build.VERSION_WITH_BUILD
build.VERSION_WITH_BUILD = "3.20.0+0000000"
import sage.models.schemas
build.VERSION_WITH_BUILD = right
"""


def clock_fault(change: str) -> str:
    """Make the server store ``change`` instead of the time ``now``."""
    return f"""
from datetime import datetime, timedelta
import sage.adapters.content_store_postgres, sage.services.ingestion, sage.services.lifecycle
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        now = datetime.now(tz)
        return {change}
for module in (
    sage.adapters.content_store_postgres, sage.services.ingestion, sage.services.lifecycle
):
    module.datetime = Clock
"""


TIMES_AHEAD: Final = clock_fault("now + timedelta(hours=20)")
TIMES_IN_WHOLE_SECONDS: Final = clock_fault("now.replace(microsecond=0)")

#: The time of indexing is stored an hour too early, before the document existed.
INDEXED_TOO_EARLY: Final = """
from datetime import datetime, timedelta
import sage.adapters.content_store_postgres as store
class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) - timedelta(hours=1)
store.datetime = Clock
"""

#: A document whose text holds the marker cannot be indexed a second time.
SECOND_INDEXING_FAILS: Final = """
from sage.services.ingestion import IngestionService
index = IngestionService._embed_chunks
seen = set()
async def once(self, work, *args, **kwargs):
    if work.document_id in seen:
        raise RuntimeError("planted: indexing failed")
    seen.add(work.document_id)
    return await index(self, work, *args, **kwargs)
IngestionService._embed_chunks = once
"""

#: Listing the staged links crashes, so the answer holds the reference of an error.
LISTING_CRASHES: Final = """
from sage.services.staging_edges import StagingEdgesService
async def crash(self, *args, **kwargs):
    raise RuntimeError("planted: no list")
StagingEdgesService.list_staging_edges = crash
"""
