"""A selected snapshot copied onto an independent search surface."""

import os
from dataclasses import replace

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from sage.adapters.interfaces import (
    LEGACY_DOCUMENT_HEADER_CHUNK_INDEX,
    LEGACY_DOCUMENT_HEADER_HEADING_PATH,
)
from sage.storage.postgres.schema import EMBEDDING_DIM, assert_disposable_target
from scripts.private_evaluation import storage
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import (
    SENTINELS,
    invented_source,
    postgres_bin,
    short_directory,
)
from tests.sage.test_private_evaluation_storage import configured

ALPHA = "00000001_alpha"
BETA = "00000002_beta"
GAMMA = "00000003_gamma"
TABLES = ("documents", "document_tags", "chunks", "document_surface")


def vector(first, second=0):
    return str([first, second] + [0] * (EMBEDDING_DIM - 2))


@pytest.fixture
def source(pg_dsn):
    with invented_source(pg_dsn) as made:
        with psycopg.connect(pg_dsn) as conn:
            conn.execute(sql.SQL("SET search_path TO {},public").format(sql.Identifier(made.vault)))
            conn.execute("UPDATE documents SET tags='[\"École\"]',title='École'")
            conn.execute("INSERT INTO document_tags SELECT id,'École' FROM documents")
            for key in (ALPHA, GAMMA):
                for position, text, embedding in [
                    (LEGACY_DOCUMENT_HEADER_CHUNK_INDEX, "header", vector(1)),
                    (0, "École", vector(1, 0.75)),
                    (1, "École", vector(1, -0.75)),
                    (2, "missing", None),
                    (3, "zero", vector(0)),
                ]:
                    conn.execute(
                        "INSERT INTO chunks(document_id,heading_path,content,"
                        "keyword_content,chunk_index,section_index,embedding) "
                        "VALUES (%s,%s,%s,%s,%s,0,%s)",
                        (
                            key,
                            LEGACY_DOCUMENT_HEADER_HEADING_PATH if position < 0 else "Room",
                            text,
                            "cell" if position == 2 else None,
                            position,
                            embedding,
                        ),
                    )
            for key in (ALPHA, BETA, GAMMA):
                conn.execute(
                    "INSERT INTO document_surface(document_id,matchable,orienting,"
                    "embedding,authored_embedding) VALUES (%s,'École','map',%s,%s)",
                    (key, vector(1), key != ALPHA),
                )
        yield made


@pytest.fixture
def target(source):
    name = assert_disposable_target("sage_test_" + os.urandom(5).hex())
    with psycopg.connect(source.dsn) as conn:
        version = conn.execute("SHOW server_version").fetchone()[0]
    try:
        yield storage.DisposableServer("localhost", source.dsn, version), name
    finally:
        source.admin("DROP SCHEMA IF EXISTS {} CASCADE", name)


def rows(source, name, ids=None):
    with psycopg.connect(source.dsn) as conn:
        result = {}
        for table in TABLES:
            key = "id" if table == "documents" else "document_id"
            query = sql.SQL(
                "SELECT to_jsonb(t) FROM {}.{} t WHERE %s::text[] IS NULL OR {}=ANY(%s::text[]) "
                'ORDER BY to_jsonb(t)::text COLLATE "C"'
            ).format(sql.Identifier(name), sql.Identifier(table), sql.Identifier(key))
            result[table] = [r[0] for r in conn.execute(query, (ids, ids))]
        return result


async def copy(source, target, **changes):
    from scripts.private_evaluation.copying import copy_population

    config = configured(source, **changes)
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        population = await storage.resolve_population(reader, config)
        return await copy_population(reader, source.vault, population, *target)


async def test_copy_equals_source(source, target):
    counts = await copy(source, target)
    expected = rows(source, source.vault, [ALPHA, BETA])
    assert len(expected["chunks"]) == 5
    assert rows(source, target[1]) == expected
    assert counts["documents"] == 2 and counts["passages"] == 4
    assert counts["missing_vectors"] == 1
    assert counts["surfaces"] == counts["tags"] == 2
    assert counts["source"] == counts["copy"]
    assert all(counts["source"][key] for key in ("postgres", "vector"))


async def test_only_the_population_is_copied(source, target):
    await copy(source, target, population=[BETA])
    assert rows(source, target[1]) == rows(source, source.vault, [BETA])
    assert all(rows(source, source.vault, [GAMMA]).values())


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE chunks SET embedding=(ARRAY[2::real] || (embedding::real[])[2:])::vector "
        "WHERE chunk_index=0",
        "UPDATE chunks SET chunk_index=20 WHERE chunk_index=1",
        "UPDATE document_tags SET tag='changed'",
        "INSERT INTO chunks(document_id, heading_path, content, chunk_index) "
        "VALUES ('extra','Hall','extra',0)",
        "ALTER TABLE chunks DROP COLUMN tsv, ADD COLUMN tsv tsvector "
        "GENERATED ALWAYS AS (''::tsvector) STORED",
    ],
)
async def test_a_changed_copy_is_refused(source, target, monkeypatch, change):
    from scripts.private_evaluation import copying

    verify = copying._verify
    altered = False

    async def corrupt(conn, *args):
        nonlocal altered
        await conn.execute(change)
        altered = True
        return await verify(conn, *args)

    monkeypatch.setattr(copying, "_verify", corrupt)
    with pytest.raises(Refused) as exc:
        await copy(source, target)
    assert altered and exc.value.reason is Reason.COPY_DIFFERS


@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE {}.documents DROP COLUMN created_by_name",
        "ALTER TABLE {}.documents ALTER COLUMN created_by_name TYPE varchar",
        "ALTER TABLE {}.chunks ALTER COLUMN tsv DROP EXPRESSION",
    ],
)
async def test_an_older_source_is_refused(source, target, change):
    source.admin(change, source.vault)
    with pytest.raises(Refused) as exc:
        await copy(source, target)
    assert exc.value.reason is Reason.SOURCE_SCHEMA


async def test_column_order_does_not_matter(source, target):
    source.admin("ALTER TABLE {}.documents DROP COLUMN created_by_name", source.vault)
    source.admin(
        "ALTER TABLE {}.documents ADD COLUMN created_by_name text DEFAULT 'Heron'", source.vault
    )
    await copy(source, target)
    assert rows(source, target[1]) == rows(source, source.vault, [ALPHA, BETA])


async def linguistic_results(server):
    async with await server.connect() as conn:
        return await (
            await conn.execute("""SELECT to_tsvector('english','École ÉCOLE')::text,
            'École' ILIKE '%éCOLE%', array_agg(id ORDER BY id)
            FROM unnest(ARRAY['a_b','a1','ab','B']) AS t(id)""")
        ).fetchone()


@pytest.mark.parametrize("spellings", [("en_US.UTF-8", "en_US.utf8"), ("C",)])
async def test_throwaway_database_takes_the_source_locale(spellings):
    with short_directory() as root:
        async with storage.disposable_server(postgres_bin(), root / "pg") as server:
            async with await server.connect() as conn:
                for spelling in spellings:
                    try:
                        await conn.execute(
                            sql.SQL(
                                "CREATE DATABASE reference TEMPLATE template0 LOCALE {}"
                            ).format(sql.Literal(spelling))
                        )
                        break
                    except psycopg.errors.InvalidParameterValue, psycopg.errors.WrongObjectType:
                        continue
                else:
                    pytest.skip("no US English UTF-8 locale")
            reference = replace(server, conninfo=make_conninfo(server.conninfo, dbname="reference"))
            expected = await linguistic_results(reference)
            if spelling == "C":
                assert not expected[1]
            else:
                assert expected[1] and "école" in expected[0]
            async with await reference.connect() as conn:
                await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
                reader = storage.SourceReader(conn, await storage._identify(conn))
                locale = await storage.source_locale(reader)
            candidate = await server.create_database("candidate", locale)
            assert await linguistic_results(candidate) == expected


async def test_unknown_locale_is_refused(monkeypatch):
    attempted = []
    creation = storage._creation

    def observe(name, locale):
        attempted.append((locale.collate, locale.ctype))
        return creation(name, locale)

    monkeypatch.setattr(storage, "_creation", observe)
    with short_directory() as root:
        async with storage.disposable_server(postgres_bin(), root / "pg") as server:
            bad = storage.Locale("c", "zz_no_such.UTF-8", "zz_no_such.UTF-8", None, None)
            with pytest.raises(Refused) as exc:
                await server.create_database("candidate", bad)
            assert exc.value.reason is Reason.SOURCE_LOCALE
            assert attempted == [("zz_no_such.UTF-8",) * 2, ("zz_no_such.utf8",) * 2]


async def test_source_is_only_read(source, target):
    from scripts.private_evaluation.copying import copy_population

    before = rows(source, source.vault)
    config = configured(source)
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        population = await storage.resolve_population(reader, config)
        identity = (
            "SELECT transaction_timestamp(),pg_backend_pid(),"
            "pg_current_snapshot()::text,current_setting('transaction_read_only') AS ro"
        )
        first = await reader.fetch(identity)
        assert first[0]["ro"] == "on"
        await copy_population(reader, source.vault, population, *target)
        assert await reader.fetch(identity) == first
    assert rows(source, source.vault) == before


async def test_library_versions_follow_each_server(source, target, monkeypatch):
    from scripts.private_evaluation import copying

    def distinguish(fetch, version):
        async def run(connection, query, *args):
            result = await fetch(connection, query, *args)
            if isinstance(query, str) and "pg_available_extensions" in query:
                assert len(result) == 1
                result[0]["default_version"] = version
            return result

        return run

    monkeypatch.setattr(
        storage.SourceReader, "fetch", distinguish(storage.SourceReader.fetch, "0.8.1")
    )
    monkeypatch.setattr(copying, "_fetch", distinguish(copying._fetch, "0.8.2"))
    server, name = target
    counts = await copy(source, (replace(server, version="other"), name))
    assert counts["source"]["postgres"] == server.version
    assert counts["copy"]["postgres"] == "other"
    assert counts["source"]["vector"] == "0.8.1"
    assert counts["copy"]["vector"] == "0.8.2"


async def test_population_order_must_agree(source, target, monkeypatch):
    from scripts.private_evaluation import copying

    fetch = copying._fetch

    async def other_order(conn, query, *args):
        result = await fetch(conn, query, *args)
        if query == "SELECT id FROM documents ORDER BY id":
            return result[::-1]
        return result

    monkeypatch.setattr(copying, "_fetch", other_order)
    with pytest.raises(Refused) as exc:
        await copy(source, target)
    assert exc.value.reason is Reason.COPY_DIFFERS
