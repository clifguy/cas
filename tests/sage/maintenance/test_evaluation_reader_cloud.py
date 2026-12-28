"""Granting and revoking one login's read access to one vault, on a real server."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql

from sage.maintenance import evaluation_reader_cloud as reader
from sage.storage.postgres import managed_identity
from tests.helpers.private_evaluation import InventedSource, invented_source

ROLE = "id-test-reader-" + os.urandom(4).hex()


@pytest.fixture
def source(pg_dsn: str) -> Iterator[InventedSource]:
    """A vault whose login, unlike the shared helper's, starts with no access."""
    with invented_source(pg_dsn) as made:
        made.admin("CREATE ROLE {} LOGIN", ROLE)
        try:
            yield made
        finally:
            made.admin("DROP OWNED BY {}", ROLE)
            made.admin("DROP ROLE {}", ROLE)


def privileges(source: InventedSource) -> set[tuple[str, str]]:
    with psycopg.connect(source.dsn) as conn:
        return {
            (table, right)
            for table, right in conn.execute(
                "SELECT c.relname, a.privilege_type FROM pg_class c"
                " CROSS JOIN LATERAL aclexplode(c.relacl) a"
                " WHERE c.relnamespace = %s::regnamespace AND a.grantee = %s::regrole",
                (source.vault, f'"{ROLE}"'),
            )
        }


def usage(source: InventedSource) -> bool:
    with psycopg.connect(source.dsn) as conn:
        return conn.execute(
            "SELECT has_schema_privilege(%s, %s, 'USAGE')", (ROLE, source.vault)
        ).fetchone()[0]


async def change(source: InventedSource, *, grant: bool = True, apply: bool = True, **names) -> str:
    async with await psycopg.AsyncConnection.connect(source.dsn, autocommit=True) as conn:
        return await reader.change_access(
            conn,
            vault_id=names.get("vault", source.vault),
            role=names.get("role", ROLE),
            grant=grant,
            apply=apply,
        )


async def test_grant_allows_reading_that_vault_only(source: InventedSource) -> None:
    await change(source)
    # Named here, so that widening the grant has to be a decision.
    tables = {"vault_config", "documents", "document_tags", "chunks", "document_surface"}
    assert privileges(source) == {(t, "SELECT") for t in tables}
    with psycopg.connect(source.dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(ROLE)))
        name = sql.Identifier(source.vault)
        assert conn.execute(sql.SQL("SELECT count(*) FROM {}.documents").format(name)).fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql.SQL("DELETE FROM {}.documents").format(name))


async def test_a_grant_that_fails_partway_changes_nothing(
    source: InventedSource, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reader, "TABLES", (*reader.TABLES, "absent"))
    with pytest.raises(psycopg.errors.UndefinedTable):
        await change(source)
    assert not privileges(source)
    assert not usage(source)


async def test_preview_changes_nothing(source: InventedSource) -> None:
    assert "Preview" in await change(source, apply=False)
    assert not privileges(source)
    assert not usage(source)


async def test_revoke_removes_everything_and_repeats_safely(source: InventedSource) -> None:
    await change(source)
    await change(source)
    source.admin("GRANT SELECT ON {}.edges TO {}", source.vault, ROLE)
    for _ in range(2):
        await change(source, grant=False)
        assert not privileges(source)
        assert not usage(source)


@pytest.mark.parametrize(
    ("statement", "names"),
    [
        ("ALTER ROLE {} CREATEDB", ("role",)),
        ("ALTER ROLE {} CREATEROLE", ("role",)),
        ("ALTER ROLE {} SUPERUSER", ("role",)),
        ("ALTER ROLE {} REPLICATION", ("role",)),
        ("ALTER ROLE {} BYPASSRLS", ("role",)),
        *[
            (f"GRANT {right} ON {{}}.documents TO {{}}", ("vault", "role"))
            for right in ("INSERT", "DELETE", "TRUNCATE", "TRIGGER")
        ],
        ("GRANT pg_read_all_data TO {}", ("role",)),
        ("GRANT CREATE ON SCHEMA {} TO {}", ("vault", "role")),
        ("GRANT UPDATE ON {}.documents TO {}", ("vault", "role")),
        ("GRANT UPDATE (title) ON {}.documents TO {}", ("vault", "role")),
    ],
)
async def test_a_login_with_other_rights_is_refused(
    source: InventedSource, statement: str, names: tuple[str, ...]
) -> None:
    values = {"vault": source.vault, "role": ROLE}
    source.admin(statement, *(values[n] for n in names))
    before = privileges(source)
    with pytest.raises(reader.AccessRefused, match="more than read"):
        await change(source)
    assert privileges(source) == before
    # Removing access must still work for a login that should not have it, and says
    # so when a wider right leaves the vault readable.
    wider = "pg_read_all_data" in statement or "SUPERUSER" in statement
    with pytest.raises(reader.AccessRemains) if wider else nullcontext():
        await change(source, grant=False)
    assert not privileges(source)


@pytest.mark.parametrize(
    ("made", "right"),
    [
        ("CREATE TABLE {}.kept (id int)", "GRANT INSERT ON {}.kept TO {}"),
        ("CREATE SEQUENCE {}.kept", "GRANT USAGE ON SEQUENCE {}.kept TO {}"),
    ],
)
async def test_a_login_that_can_write_elsewhere_is_refused(
    source: InventedSource, made: str, right: str
) -> None:
    elsewhere = f"{source.vault}_other"
    source.admin("CREATE SCHEMA {}", elsewhere)
    try:
        source.admin(made, elsewhere)
        source.admin(right, elsewhere, ROLE)
        with pytest.raises(reader.AccessRefused, match="more than read"):
            await change(source)
    finally:
        source.admin("DROP SCHEMA {} CASCADE", elsewhere)


async def test_revoke_reports_access_it_could_not_remove(source: InventedSource) -> None:
    await change(source)
    source.admin("GRANT pg_read_all_data TO {}", ROLE)
    with pytest.raises(reader.AccessRemains, match="can still read"):
        await change(source, grant=False)
    # What it could remove stays removed.
    assert not privileges(source)
    source.admin("REVOKE pg_read_all_data FROM {}", ROLE)
    await change(source, grant=False)


async def test_a_login_that_can_create_in_the_database_is_refused(source: InventedSource) -> None:
    with psycopg.connect(source.dsn) as conn:
        database = conn.info.dbname
    source.admin("GRANT CREATE ON DATABASE {} TO {}", database, ROLE)
    with pytest.raises(reader.AccessRefused, match="more than read"):
        await change(source)
    source.admin("REVOKE CREATE ON DATABASE {} FROM {}", database, ROLE)


async def test_unknown_names_are_refused(source: InventedSource) -> None:
    with pytest.raises(reader.AccessRefused, match="login"):
        await change(source, role="id-absent")
    with pytest.raises(reader.AccessRefused, match="vault"):
        await change(source, vault="absent_vault")
    with pytest.raises(ValueError):
        await change(source, vault="public")
    with pytest.raises(ValueError):
        await change(source, role='x"; DROP')


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (None, 0),
        (reader.AccessRefused("zz-refused"), 2),
        (ValueError("zz-invalid"), 2),
        (reader.AccessRemains("zz-remains"), 1),
    ],
)
async def test_only_a_completed_change_exits_with_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: Exception | None,
    status: int,
) -> None:
    @asynccontextmanager
    async def connected() -> AsyncIterator[None]:
        yield None

    async def connect(*_: object, **__: object) -> object:
        return connected()

    async def decide(*_: object, **__: object) -> str:
        if outcome:
            raise outcome
        return "zz-done"

    async def close() -> None:
        closed.append(True)

    closed: list[bool] = []
    postgres = SimpleNamespace(host="db.invalid", database="d", user="u")
    monkeypatch.setattr(reader, "config_from_env", lambda _: SimpleNamespace(postgres=postgres))
    monkeypatch.setattr(managed_identity, "get_postgres_credential", lambda: None)
    monkeypatch.setattr(managed_identity, "close_postgres_credential", close)
    monkeypatch.setattr(
        managed_identity,
        "make_token_auth_connection_class",
        lambda _: SimpleNamespace(connect=connect),
    )
    monkeypatch.setattr(reader, "change_access", decide)
    request = {"vault_id": "sample", "role": "id-reader", "grant": False, "apply": True}
    assert await reader._run_cloud(**request) == status
    shown = capsys.readouterr()
    assert (str(outcome) in shown.err) if outcome else ("zz-done" in shown.out)
    assert closed == [True]


@pytest.mark.parametrize(
    "missing",
    [
        {"VAULT_ID": ""},
        {"ROLE": ""},
        {"CONFIRM": "other"},
        {"CONFIRM": ""},
    ],
)
def test_request_must_be_complete_and_confirmed(
    monkeypatch: pytest.MonkeyPatch, missing: dict[str, str]
) -> None:
    monkeypatch.setattr(reader, "_run_cloud", lambda **_: pytest.fail("must not connect"))
    request = {"VAULT_ID": "sample", "ROLE": "id-reader", "CONFIRM": "sample"} | missing
    for key, value in request.items():
        monkeypatch.setenv(f"SAGE_EVALUATION_{key}", value)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", "grant_evaluation_reader")
    assert reader.main() == 2


@pytest.mark.parametrize(
    ("command", "grant"), [("grant_evaluation_reader", True), ("revoke_evaluation_reader", False)]
)
def test_command_and_flags_reach_the_change(
    monkeypatch: pytest.MonkeyPatch, command: str, grant: bool
) -> None:
    seen = []

    async def record(**request) -> int:
        seen.append(request)
        return 0

    monkeypatch.setattr(reader, "_run_cloud", record)
    for key, value in {"VAULT_ID": "sample", "ROLE": "id-reader", "CONFIRM": "sample"}.items():
        monkeypatch.setenv(f"SAGE_EVALUATION_{key}", value)
    monkeypatch.setenv("SAGE_MAINTENANCE_COMMAND", command)
    monkeypatch.delenv("SAGE_EVALUATION_APPLY", raising=False)
    assert reader.main() == 0
    monkeypatch.setenv("SAGE_EVALUATION_APPLY", "true")
    assert reader.main() == 0
    expected = {"vault_id": "sample", "role": "id-reader", "grant": grant}
    assert seen == [expected | {"apply": False}, expected | {"apply": True}]
