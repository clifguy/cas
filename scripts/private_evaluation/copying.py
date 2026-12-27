"""Copy and verify the selected search rows, one document at a time."""

from collections import Counter
from collections.abc import Iterable, Sequence
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row

from sage.adapters.interfaces import LEGACY_DOCUMENT_HEADER_CHUNK_INDEX

from .refusals import Reason, Refused
from .storage import DisposableServer, Population, SourceReader

type Columns = dict[str, tuple[str, str]]
type Row = dict[str, Any]

# The key and order are properties of the tables, never supplied by a query.
_TABLES = {
    "documents": ("id", "id"),
    "document_tags": ("document_id", "tag"),
    "chunks": ("document_id", "chunk_index"),
    "document_surface": ("document_id", "document_id"),
}
_COLUMNS = """
SELECT a.attname, format_type(a.atttypid,a.atttypmod) AS kind, a.attgenerated
FROM pg_attribute a JOIN pg_class c ON a.attrelid=c.oid
JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE n.nspname=%s AND c.relname=%s AND a.attnum>0 AND NOT a.attisdropped
ORDER BY a.attnum
"""
_VECTOR = "SELECT default_version FROM pg_available_extensions WHERE name='vector'"


async def _fetch(
    conn: AsyncConnection, query: str | sql.Composable, params: Sequence[Any] = ()
) -> list[Row]:
    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchall()


def _schema(columns: list[Row]) -> Columns:
    return {c["attname"]: (c["kind"], c["attgenerated"]) for c in columns}


def _select(vault: str, table: str, columns: Iterable[str]) -> sql.Composed:
    key, order = _TABLES[table]
    fields = sql.SQL(",").join(
        sql.SQL("{}::text AS {}").format(sql.Identifier(c), sql.Identifier(c)) for c in columns
    )
    return sql.SQL("SELECT {} FROM {} AS t WHERE {}=%s ORDER BY t.{}").format(
        fields,
        sql.Identifier(vault, table),
        sql.Identifier(key),
        sql.Identifier(order),
    )


async def _copy_rows(
    conn: AsyncConnection,
    reader: SourceReader,
    vault: str,
    table: str,
    columns: Columns,
    doc_id: str,
) -> None:
    ordinary = [c for c, (_, generated) in columns.items() if not generated]
    rows = await reader.fetch(_select(vault, table, ordinary), (doc_id,))
    if rows:
        # The named destination columns supply the input types for the text
        # parameters. Never decode a vector into Python floats or key it by text.
        statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(",").join(map(sql.Identifier, ordinary)),
            sql.SQL(",").join(sql.Placeholder(c) for c in ordinary),
        )
        async with conn.cursor() as cursor:
            await cursor.executemany(statement, rows)


async def _verify(
    conn: AsyncConnection,
    reader: SourceReader,
    vault: str,
    name: str,
    schemas: dict[str, Columns],
    ids: list[str],
) -> dict[str, int]:
    expected = await reader.fetch(
        sql.SQL("SELECT id FROM {} WHERE id=ANY(%s) ORDER BY id").format(
            sql.Identifier(vault, "documents")
        ),
        (ids,),
    )
    if len(expected) != len(ids) or expected != await _fetch(
        conn, "SELECT id FROM documents ORDER BY id"
    ):
        raise Refused(Reason.COPY_DIFFERS)
    counts = Counter()
    for table, columns in schemas.items():
        total = 0
        for doc_id in ids:
            original = await reader.fetch(_select(vault, table, columns), (doc_id,))
            copied = await _fetch(conn, _select(name, table, columns), (doc_id,))
            if original != copied:
                raise Refused(Reason.COPY_DIFFERS)
            total += len(copied)
            if table == "chunks":
                for row in copied:
                    if int(row["chunk_index"]) > LEGACY_DOCUMENT_HEADER_CHUNK_INDEX:
                        counts["passages"] += 1
                        counts["missing_vectors"] += row["embedding"] is None
        actual = await _fetch(
            conn, sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
        )
        if actual[0]["n"] != total:
            raise Refused(Reason.COPY_DIFFERS)
        counts[table] = total
    return {
        "documents": counts["documents"],
        "tags": counts["document_tags"],
        "surfaces": counts["document_surface"],
        "passages": counts["passages"],
        "missing_vectors": counts["missing_vectors"],
    }


async def copy_population(
    reader: SourceReader, vault: str, population: Population, server: DisposableServer, name: str
) -> dict:
    """Refuse a schema mismatch before inserting and verify even generated search text."""
    await server.create_vault(name)
    ids = [d["id"] for d in population.documents]
    async with await server.connect() as conn, conn.transaction():
        await conn.execute(
            sql.SQL("SET LOCAL search_path TO {},public").format(sql.Identifier(name))
        )
        schemas = {}
        for table in _TABLES:
            source = _schema(await reader.fetch(_COLUMNS, (vault, table)))
            target = _schema(await _fetch(conn, _COLUMNS, (name, table)))
            if not target or source != target:
                raise Refused(Reason.SOURCE_SCHEMA)
            schemas[table] = target
        for doc_id in ids:
            for table, columns in schemas.items():
                await _copy_rows(conn, reader, vault, table, columns, doc_id)
        counts = await _verify(conn, reader, vault, name, schemas, ids)
        return counts | {
            "source": {
                "postgres": population.server_version,
                "vector": (await reader.fetch(_VECTOR))[0]["default_version"],
            },
            "copy": {
                "postgres": server.version,
                "vector": (await _fetch(conn, _VECTOR))[0]["default_version"],
            },
        }
