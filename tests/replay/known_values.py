"""Name a run's own values from its files and its database, and check its stored times.

An answer that reports a wrong id or time cannot confirm itself this way: what it
shows is compared with what the run stored.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import psycopg
from psycopg import sql

from tests.replay.comparison import Finding, Names, walk

#: Documents come first, because the names of everything else contain theirs.
_ORDER: Final = ("documents", "edges", "staging_edges", "vault_config")
_LINKS: Final = ("edges", "staging_edges")
#: The time columns of a document, in the order in which they are reached.
_STAGES: Final = ("created_at", "projected_at", "indexed_at", "updated_at")
_SUCCEEDED: Final = frozenset({"abstraction_complete", "abstraction_skipped"})
_NO_FRACTION: Final = "stored time has no fraction of a second"


@dataclass
class Store:
    """One vault's stored rows, and the name of each document in it."""

    conn: psycopg.Connection[Any]
    schema: str
    #: What the names of its settings begin with.
    label: str = "vault"
    #: Document id to the step or call that stored it.
    documents: dict[str, str] = field(default_factory=dict)


def _unused(names: Names, kind: str, label: str) -> str:
    if f"<{kind} {label}>" not in names.by_name:
        return label
    n = 2
    while f"<{kind} {label} #{n}>" in names.by_name:
        n += 1
    return f"{label} #{n}"


def name_files(names: Names, folder: Path) -> None:
    """Name each source file's hash and modification time, read from the file."""
    for path in sorted(folder.iterdir()):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        names.bind("hash", f"file {path.name}", digest, given=True)
        changed = datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(tzinfo=None)
        names.bind("time", f"file {path.name}", changed.isoformat(), given=True)


def name_request(names: Names, request: Mapping[str, Any]) -> None:
    """Name the values of a replaced kind that a request itself carries.

    The value is its own name. It stands in the recorded request anyway, and the name
    is then the same whichever call sends the value first.
    """
    for _, text in walk(request):
        for kind, value in names.split(text):
            if kind is not None and value not in names.by_value:
                names.bind(kind, f"sent {value}", value, given=True)


def vault_schemas(conn: psycopg.Connection[Any]) -> list[str]:
    """Every vault in the database. A vault's schema has the vault's id as its name."""
    rows = conn.execute(
        "SELECT table_schema FROM information_schema.columns WHERE table_name = 'documents' "
        "AND column_name = 'pipeline_status' ORDER BY table_schema"
    )
    return [r[0] for r in rows]


def _tables(store: Store) -> list[str]:
    rows = store.conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
        (store.schema,),
    ).fetchall()
    if "documents" not in (found := {r[0] for r in rows}):
        raise AssertionError(f"the vault {store.schema} has no documents table")
    return [t for t in _ORDER if t in found] + sorted(found - set(_ORDER))


def _rows(store: Store, table: str) -> list[dict[str, Any]]:
    columns = [
        r[0]
        for r in store.conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = %s "
            "AND table_name = %s AND udt_name NOT IN ('vector', 'tsvector') "
            "ORDER BY ordinal_position",
            (store.schema, table),
        )
    ]
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(map(sql.Identifier, columns)), sql.Identifier(store.schema, table)
    )
    rows = [dict(zip(columns, row, strict=True)) for row in store.conn.execute(query)]
    return sorted(rows, key=lambda r: (str(r.get("created_at", "")), str(r.get("id", ""))))


def _configurations(value: Any) -> Iterator[dict[str, Any]]:
    """The processing configurations held in a document's coverage record."""
    if isinstance(value, dict):
        for key in sorted(value):
            if key == "configuration" and isinstance(value[key], dict):
                yield value[key]
            else:
                yield from _configurations(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from _configurations(item)


def order_faults(row: Mapping[str, Any]) -> list[str]:
    """Where one document's stored times are missing or out of order.

    A document is created, projected, indexed and updated, in that order, and equal
    times are in order. Version 3 keeps this once a document has its final status,
    with one exception, which is left out here: a document that failed before its
    passages were indexed again still holds the time of its earlier indexing, or none.
    """
    times = {c: datetime.fromisoformat(row[c]) if row[c] else None for c in _STAGES}
    indexed = (
        row["pipeline_status"] in _SUCCEEDED or row["processing_resume_stage"] == "abstraction"
    )
    required = _STAGES if indexed else ("created_at", "projected_at", "updated_at")
    faults = [f"no {c}" for c in required if times[c] is None]
    pairs = [("created_at", "projected_at"), ("projected_at", "updated_at")]
    pairs += [("created_at", "indexed_at"), ("indexed_at", "updated_at")]
    if indexed:
        pairs.append(("projected_at", "indexed_at"))
    for earlier, later in pairs:
        first, second = times[earlier], times[later]
        if first is not None and second is not None and first > second:
            faults.append(f"{earlier} is later than {later}")
    return faults


def _holder(store: Store, table: str, row: Mapping[str, Any], seen: dict[str, int]) -> str | None:
    """What a row belongs to, in words; ``None`` when no rule names it."""
    if table == "documents":
        return store.documents[row["id"]]
    if table == "vault_config":
        return store.label
    if table in _LINKS:
        ends = [store.documents.get(row[c], "nothing") for c in ("source_id", "target_id")]
        label = f"{ends[0]} {row['edge_type']} {ends[1]}"
        label += " staged" if table == "staging_edges" else ""
        seen[label] = seen.get(label, 0) + 1
        return label if seen[label] == 1 else f"{label} {seen[label]}"
    return store.documents.get(row.get("document_id", ""))


def _name_documents(
    names: Names, store: Store, rows: Iterable[Mapping[str, Any]], call: str | None
) -> None:
    new = [r["id"] for r in rows if r["id"] not in store.documents]
    if new and call is None:
        raise AssertionError(f"{len(new)} documents were stored by no named step")
    for i, document_id in enumerate(new, 1):
        label = f"{call} item {i}" if len(new) > 1 else str(call)
        store.documents[document_id] = _unused(names, "document", label)
    for row in rows:
        names.bind("document", store.documents[row["id"]], row["id"][:8])


def name_store(names: Names, store: Store, call: str | None = None) -> list[Finding]:
    """Name every stored value of a replaced kind by the row and column that hold it.

    Call it when the vault is at rest: before the first recorded call, and after
    each one before its answer is compared. Values that changed are named
    ``... after <call>``.

    Returns what is wrong with the stored values themselves: one in a table that no
    rule names, a time outside the run or without a fraction of a second, and a
    document whose times are out of order.
    """
    findings: list[Finding] = []
    after = f" after {call}" if call else ""
    for table in _tables(store):
        rows = _rows(store, table)
        if table == "documents":
            _name_documents(names, store, rows, call)
        seen: dict[str, int] = {}
        for row in rows:
            holder = _holder(store, table, row, seen)
            if table == "documents":
                for n, configuration in enumerate(_configurations(row["processing_coverage"]), 1):
                    text = json.dumps(configuration, sort_keys=True, separators=(",", ":"))
                    label = f"configuration {n} of {holder}"
                    label += after if f"<hash {label}>" in names.by_name else ""
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    names.bind("hash", _unused(names, "hash", label), digest)
                findings += [
                    Finding(f"stored documents {holder}", f"stored times out of order: {fault}")
                    for fault in order_faults(row)
                ]
            for column, value in row.items():
                for at, text in walk(value):
                    place = f"{holder}.{column}{at}"
                    for kind, part in names.split(text):
                        if kind is None or part in names.given:
                            continue
                        where = f"stored {table} {place}"
                        if kind == "time":
                            if not names.within_run(part):
                                findings.append(Finding(where, "stored time is outside the run"))
                                continue
                            if "." not in part:
                                findings.append(Finding(where, _NO_FRACTION))
                        if part in names.by_value:
                            continue
                        if holder is None:
                            message = f"no rule names this {kind}"
                            findings.append(Finding(f"stored {table}.{column}", message))
                            continue
                        place_name = place + (after if f"<{kind} {place}>" in names.by_name else "")
                        names.bind(kind, _unused(names, kind, place_name), part)
    return findings


def split_whole_seconds(findings: Iterable[Finding]) -> tuple[list[Finding], list[Finding]]:
    """Separate the times without a fraction of a second from the other findings.

    One stored time in a million falls exactly on a second, and is then stored
    without a fraction. So the replay counts such a time only when a second run has
    one in the same place.
    """
    found = list(findings)
    return (
        [f for f in found if f.message != _NO_FRACTION],
        [f for f in found if f.message == _NO_FRACTION],
    )


#: What one object of a later answer must show of a row, so that it counts as read back.
#: A light list of links leaves out ``created_at``, and with it most of the link.
_LINK_SHOWN: Final = ("id", "source_id", "target_id", "edge_type", "created_at")
_SHOWN: Final = {
    "documents": ("id", "title"),
    "edges": _LINK_SHOWN,
    "staging_edges": _LINK_SHOWN,
}


def _objects(value: Any) -> Iterator[tuple[bool, set[str]]]:
    """The texts directly in each object of an answer, without the zone of a time.

    Also whether the object is a link. A link names documents but does not show them.
    """
    if isinstance(value, dict):
        link = "source_id" in value
        yield link, {_bare(v) for v in value.values() if isinstance(v, str)}
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _objects(item)


def _bare(text: str) -> str:
    return text.removesuffix("Z").removesuffix("+00:00")


class ReadBack:
    """Follows whether what a sequence stored is shown by a later call.

    An answer to a write shows only what that write says of itself. So once a call
    has changed the stored data, later calls must list every document, link and staged
    link as they then are, or a wrong effect of the write would go unnoticed. A list
    leaves out most fields of a document, so each document that changed must also be
    read by itself, which shows its ``updated_at``.
    """

    def __init__(self, store: Store, *, empty: bool = False) -> None:
        """Follow ``store`` from its present state, or, if ``empty``, from nothing."""
        self._store = store
        self._rows = self._read()
        if empty:
            self._rows = {table: [] for table in self._rows}
        self._changed_by = ""
        #: What is still to be shown: its description to the texts that show it.
        self._unlisted: dict[str, set[str]] = {}
        self._unread: dict[str, set[str]] = {}

    def _read(self) -> dict[str, list[dict[str, Any]]]:
        return {table: _rows(self._store, table) for table in _tables(self._store)}

    def after(self, call: str, body: Any) -> None:
        """Take in one call, when the server is at rest again."""
        rows = self._read()
        if rows == self._rows:
            shown = list(_objects(body))
            for left in (self._unlisted, self._unread):
                for what, texts in list(left.items()):
                    about_document = what.startswith("documents ")
                    if any(texts <= o for link, o in shown if link is not about_document):
                        del left[what]
            return
        self._changed_by = call
        self._unlisted = {}
        for table, columns in _SHOWN.items():
            if self._rows.get(table) and not rows.get(table):
                # Nothing an answer shows could prove that the list is rightly empty.
                self._unlisted[f"{table}, which is now empty: keep one row in it"] = {"\0"}
            seen: dict[str, int] = {}
            for row in rows.get(table, []):
                holder = _holder(self._store, table, row, seen)
                # A link that retracts another one has no target.
                shown_as = {_bare(row[c]) for c in columns if row[c] is not None}
                self._unlisted[f"{table} {holder}"] = shown_as
        before = {row["id"]: row for row in self._rows["documents"]}
        for row in rows["documents"]:
            if row != before.get(row["id"]):
                holder = self._store.documents[row["id"]]
                self._unread[f"documents {holder}, by itself"] = {
                    row["id"],
                    _bare(row["updated_at"]),
                }
        gone = {f"documents {self._store.documents[i]}, by itself" for i in before} - {
            f"documents {self._store.documents[row['id']]}, by itself" for row in rows["documents"]
        }
        for what in gone:
            self._unread.pop(what, None)
        self._rows = rows

    def faults(self) -> list[Finding]:
        """What no call showed after the last change."""
        message = f"was not read back after {self._changed_by} changed the stored data"
        return [Finding(f"stored {what}", message) for what in (*self._unlisted, *self._unread)]


class Vaults:
    """Names and checks what every vault of a run stores, and follows its reading back.

    That is the invented vault and each one a call creates.
    """

    def __init__(
        self, names: Names, first: Store, fingerprints: Callable[[], Mapping[str, str]]
    ) -> None:
        self._names = names
        self._first = first.schema
        self._fingerprints = fingerprints
        self._stores = {first.schema: first}
        #: What was wrong with the stored values before the first call.
        self.before = self._name(None)
        self._read_back = {s: ReadBack(store) for s, store in self._stores.items()}

    def _name(self, call: str | None) -> list[Finding]:
        after = f" after {call}" if call else ""
        for vault, fingerprint in self._fingerprints().items():
            label = "vault settings" if vault == self._first else f"settings of {vault}"
            self._names.bind("hash", f"{label}{after}", fingerprint)
        for schema in vault_schemas(self._stores[self._first].conn):
            if schema not in self._stores:
                new = Store(self._stores[self._first].conn, schema, f"vault {schema}")
                self._stores[schema] = new
        return [f for store in self._stores.values() for f in name_store(self._names, store, call)]

    def after(self, call: str, body: Any) -> list[Finding]:
        """Take in one call, when the server is at rest again."""
        found = self._name(call)
        for schema, store in self._stores.items():
            if schema not in self._read_back:
                self._read_back[schema] = ReadBack(store, empty=True)
            self._read_back[schema].after(call, body)
        return found

    def faults(self) -> list[Finding]:
        """What no call showed after the last change of its vault."""
        return [f for read_back in self._read_back.values() for f in read_back.faults()]
