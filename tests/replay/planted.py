"""Invented answers for the recordings, and faults to put into a running server.

Only tests of the check itself use this. The answers let a fault be planted in a
recorded call without starting a server.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from tests.replay.comparison import RULES, Answer, Names
from tests.replay.replay import Played

STARTED: Final = datetime(2001, 1, 1, tzinfo=UTC)


def invented_names() -> Names:
    """Names of a run that began at ``STARTED`` and is one hour old."""
    return Names(started=STARTED, clock=lambda: STARTED + timedelta(hours=1))


def invented_value(kind: str, label: str) -> str:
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
        "token": digest[:11],
        "build": "9.8.7" if label == "release" else "9.8.7+abcdef0",
        "place": f"/invented/{label.replace(' ', '/')}",
    }[kind]


def _placeholders(value: Any) -> set[tuple[str, str]]:
    return {(m[1], m[2]) for m in RULES.mark.finditer(str(value))}


def invented_play(recordings: Mapping[str, Mapping[str, Any]]) -> list[Played]:
    """An undamaged answer to every recording, in order."""
    values, known = invented_names(), invented_names()
    for recording in recordings.values():
        for kind, label in sorted(_placeholders(recording["body"])):
            values.bind(kind, label, invented_value(kind, label))
            if not label.startswith("new "):
                known.bind(kind, label, invented_value(kind, label))
    return [
        Played(call, Answer(r["status"], values.fill(r["body"])), known)
        for call, r in recordings.items()
    ]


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
