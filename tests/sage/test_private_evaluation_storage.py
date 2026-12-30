"""The source stays read-only and only a run's own server accepts writes."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from scripts.private_evaluation import storage
from scripts.private_evaluation.refusals import Reason, Refused
from scripts.private_evaluation.settings import Settings, parse_settings
from tests.helpers.private_evaluation import (
    SENTINELS,
    InventedSource,
    invented_source,
    postgres_bin,
    settings,
    short_directory,
    vector_postgres_bin,
)


@pytest.fixture
def source(pg_dsn: str) -> Iterator[InventedSource]:
    with invented_source(pg_dsn) as made:
        yield made


def configured(source: InventedSource, **changes: Any) -> Settings:
    value = settings(vault=source.vault, source=source.source, **changes)
    return parse_settings(json.dumps(value).encode())


async def refusal(config: Settings) -> Reason:
    with pytest.raises(Refused) as caught:
        async with storage.open_source(config, SENTINELS["password"]) as reader:
            await storage.resolve_population(reader, config)
    return caught.value.reason


async def test_reads_one_snapshot_despite_a_later_commit(source: InventedSource) -> None:
    config = configured(source)
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        before = await storage.resolve_population(reader, config)
        source.admin("DELETE FROM {}.documents", source.vault)
        after = await storage.resolve_population(reader, config)
        assert reader.identity.isolation == "repeatable read"
        assert reader.identity.read_only == "on"
    assert [row["id"] for row in before.documents] == ["00000001_alpha", "00000002_beta"]
    assert before == after
    with psycopg.connect(source.dsn) as conn:
        found = conn.execute(f'SELECT count(*) FROM "{source.vault}".documents')  # noqa: S608
        assert found.fetchone() == (0,)


async def test_explicit_population_and_states_are_resolved_exactly(source: InventedSource) -> None:
    config = configured(
        source, population=["00000003_gamma"], lifecycle_states=["retired", "current"]
    )
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        found = await storage.resolve_population(reader, config)
    assert [(r["id"], r["source_content_hash"]) for r in found.documents] == [
        ("00000003_gamma", "sha256:00000003_gamma")
    ]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"lifecycle_states": ["current", "imagined"]}, Reason.UNKNOWN_STATE),
        ({"lifecycle_states": ["unused"]}, Reason.EMPTY_POPULATION),
        ({"population": ["00000001_alpha", "00000009_absent"]}, Reason.UNKNOWN_DOCUMENT),
        ({"population": ["00000001_alpha", "00000003_gamma"]}, Reason.UNKNOWN_DOCUMENT),
    ],
)
async def test_population_never_shrinks_silently(
    source: InventedSource, changes: dict[str, Any], reason: Reason
) -> None:
    assert await refusal(configured(source, **changes)) is reason


async def test_unknown_vault_is_refused(source: InventedSource) -> None:
    value = settings(vault="sage_test_absent", source=source.source)
    assert await refusal(parse_settings(json.dumps(value).encode())) is Reason.UNKNOWN_VAULT


async def test_vault_needs_exactly_one_configuration(source: InventedSource) -> None:
    config = configured(source)
    source.admin("DELETE FROM {}.vault_config", source.vault)
    assert await refusal(config) is Reason.UNKNOWN_VAULT


async def test_source_transaction_refuses_writes(source: InventedSource) -> None:
    config = configured(source)
    source.admin("CREATE SEQUENCE {}.counter", source.vault)
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        async with storage.open_source(config, SENTINELS["password"]) as reader:
            # Granted only now, because a login that already had it would be refused.
            source.admin("GRANT USAGE ON SEQUENCE {}.counter TO {}", source.vault, source.role)
            await reader.fetch("SELECT nextval(%s)", (f"{source.vault}.counter",))


@pytest.mark.parametrize(
    "statement",
    [
        "COMMIT",
        "ROLLBACK",
        "SET ROLE NONE",
        "SET TRANSACTION READ WRITE",
        "VACUUM",
        "CREATE TEMP TABLE copied (x int)",
        "SELECT 1 AS x INTO TEMP copied",
        "INSERT INTO documents DEFAULT VALUES",
        "WITH gone AS (DELETE FROM {vault}.documents RETURNING id) SELECT * FROM gone",
        "SELECT lo_create(0)",
        "COMMIT; SELECT 1",
        "SELECT 1; COMMIT",
    ],
)
async def test_reader_accepts_one_query_and_nothing_else(
    source: InventedSource, statement: str
) -> None:
    config = configured(source)
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        assert await reader.fetch("SELECT 1 AS x") == [{"x": 1}]
    with pytest.raises(psycopg.errors.Error):
        async with storage.open_source(config, SENTINELS["password"]) as reader:
            await reader.fetch(statement.format(vault=f'"{source.vault}"'))
    async with storage.open_source(config, SENTINELS["password"]) as reader:
        assert len((await storage.resolve_population(reader, config)).documents) == 2


async def test_source_session_defaults_to_reading(source: InventedSource) -> None:
    """These settings outlive the transaction, unlike the checks made inside it."""
    async with storage.open_source(configured(source), SENTINELS["password"]) as reader:
        found = await reader.fetch(
            "SELECT current_setting('default_transaction_read_only') AS a,"
            " current_setting('row_security') AS b"
        )
    assert found == [{"a": "on", "b": "off"}]


async def test_leaving_the_snapshot_is_detected(source: InventedSource) -> None:
    config = configured(source)
    with pytest.raises(Refused) as caught:
        async with storage.open_source(config, SENTINELS["password"]) as reader:
            # Only by reaching past the reader, which itself refuses to do this.
            conn = reader._SourceReader__conn
            await conn.execute("COMMIT")
            await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
    assert caught.value.reason is Reason.SNAPSHOT_LOST


@pytest.mark.parametrize(
    ("grant", "reason"),
    [
        ("GRANT INSERT ON {vault}.documents TO {role}", Reason.SOURCE_CAN_WRITE),
        ("GRANT UPDATE (title) ON {vault}.documents TO {role}", Reason.SOURCE_CAN_WRITE),
        *[
            (f"GRANT {right} ON {{vault}}.edges TO {{role}}", Reason.SOURCE_CAN_WRITE)
            for right in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "TRIGGER", "MAINTAIN")
        ],
        *[
            (
                f"CREATE {relation}; GRANT DELETE ON {{vault}}.extra TO {{role}}",
                Reason.SOURCE_CAN_WRITE,
            )
            for relation in (
                "VIEW {vault}.extra AS SELECT 1 AS x",
                "MATERIALIZED VIEW {vault}.extra AS SELECT 1 AS x",
                "TABLE {vault}.extra (x int) PARTITION BY LIST (x)",
                "FOREIGN DATA WRAPPER {vault}; CREATE SERVER {vault} FOREIGN DATA WRAPPER {vault};"
                " CREATE FOREIGN TABLE {vault}.extra (x int) SERVER {vault}",
            )
        ],
        *[
            (
                f"CREATE SEQUENCE {{vault}}.extra; GRANT {right} ON SEQUENCE {{vault}}.extra"
                " TO {role}",
                Reason.SOURCE_CAN_WRITE,
            )
            for right in ("USAGE", "UPDATE")
        ],
        ("GRANT pg_maintain TO {role}", Reason.SOURCE_CAN_WRITE),
        ("ALTER ROLE {role} CREATEDB", Reason.SOURCE_ADMINISTERS),
        ("ALTER ROLE {role} REPLICATION", Reason.SOURCE_ADMINISTERS),
        ("GRANT pg_execute_server_program TO {role}", Reason.SOURCE_ADMINISTERS),
        ("ALTER TABLE {vault}.edges OWNER TO {role}", Reason.SOURCE_CAN_WRITE),
        ("GRANT CREATE ON SCHEMA {vault} TO {role}", Reason.SOURCE_CAN_CREATE),
        ("GRANT CREATE ON DATABASE {database} TO {role}", Reason.SOURCE_CAN_CREATE),
        ("ALTER ROLE {role} SUPERUSER", Reason.SOURCE_ADMINISTERS),
        ("ALTER ROLE {role} CREATEROLE", Reason.SOURCE_ADMINISTERS),
        ("GRANT pg_write_all_data TO {role}", Reason.SOURCE_CAN_WRITE),
        ("GRANT pg_write_server_files TO {role}", Reason.SOURCE_ADMINISTERS),
    ],
)
async def test_role_able_to_change_the_source_is_refused(
    source: InventedSource, grant: str, reason: Reason
) -> None:
    config = configured(source)
    async with storage.open_source(config, SENTINELS["password"]):
        pass
    names = {"vault": source.vault, "role": source.role, "database": source.source["database"]}
    quoted = {k: f'"{v}"' for k, v in names.items()}
    source.admin(grant.format(**quoted))
    assert await refusal(config) is reason


@pytest.mark.parametrize("grantee", ["the login", "everyone"])
async def test_write_access_in_another_schema_is_refused(
    source: InventedSource, grantee: str
) -> None:
    config, other = configured(source), source.vault + "_other"
    source.admin("CREATE SCHEMA {}", other)
    try:
        source.admin("CREATE TABLE {}.notes (x int)", other)
        async with storage.open_source(config, SENTINELS["password"]):
            pass
        if grantee == "everyone":
            source.admin("GRANT INSERT ON {}.notes TO PUBLIC", other)
        else:
            source.admin("GRANT INSERT ON {}.notes TO {}", other, source.role)
        assert await refusal(config) is Reason.SOURCE_CAN_WRITE
    finally:
        source.admin("DROP SCHEMA {} CASCADE", other)


async def test_write_access_through_an_uninherited_role_is_refused(source: InventedSource) -> None:
    other = "sage_test_writer_" + os.urandom(4).hex()
    source.admin("CREATE ROLE {}", other)
    try:
        source.admin("GRANT INSERT ON {}.documents TO {}", source.vault, other)
        source.admin("ALTER ROLE {} NOINHERIT", source.role)
        source.admin("GRANT {} TO {}", other, source.role)
        assert await refusal(configured(source)) is Reason.SOURCE_CAN_WRITE
    finally:
        source.admin("DROP OWNED BY {}", other)
        source.admin("DROP ROLE {}", other)


async def test_role_setting_cannot_hide_the_logins_own_rights(source: InventedSource) -> None:
    other = "sage_test_plain_" + os.urandom(4).hex()
    source.admin("CREATE ROLE {}", other)
    try:
        source.admin("GRANT USAGE ON SCHEMA {} TO {}", source.vault, other)
        source.admin("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}", source.vault, other)
        source.admin("GRANT {} TO {}", other, source.role)
        source.admin("ALTER ROLE {} SET role = {}", source.role, other)
        config = configured(source)
        async with storage.open_source(config, SENTINELS["password"]) as reader:
            assert await reader.fetch("SELECT current_user::text AS u") == [{"u": other}]
        source.admin("GRANT INSERT ON {}.documents TO {}", source.vault, source.role)
        assert await refusal(config) is Reason.SOURCE_CAN_WRITE
    finally:
        source.admin("DROP OWNED BY {}", other)
        source.admin("DROP ROLE {}", other)


# The disposable server


@pytest.fixture
def run_directory() -> Iterator[Path]:
    with short_directory() as folder:
        yield folder


async def test_server_lives_only_inside_the_run(run_directory: Path) -> None:
    folder = run_directory / "pg"
    async with storage.disposable_server(postgres_bin(), folder) as server:
        async with await server.connect() as conn:
            await conn.execute("CREATE TABLE written (x int)")
            await conn.execute("INSERT INTO written VALUES (1)")
            shown = await (
                await conn.execute(
                    "SELECT current_setting('listen_addresses'), current_setting('data_directory')"
                )
            ).fetchone()
        assert shown == ("", str(folder / "data"))
        pid = storage.server_pid(folder)
        assert pid is not None and server.version
        # Its own session, so a terminal interrupt does not reach it directly.
        assert os.getsid(pid) == pid
        spelled = folder / ".." / folder.name
        assert storage.server_pid(spelled) == pid
        assert folder.stat().st_mode & 0o077 == 0
    assert not folder.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_server_is_removed_when_the_run_fails(run_directory: Path) -> None:
    folder = run_directory / "pg"
    with pytest.raises(RuntimeError, match="invented"):
        async with storage.disposable_server(postgres_bin(), folder):
            pid = storage.server_pid(folder)
            raise RuntimeError("invented")
    assert not folder.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_another_server_is_never_handed_out(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch, pg_dsn: str
) -> None:
    binaries = postgres_bin()
    monkeypatch.setattr(storage, "_server_conninfo", lambda folder: pg_dsn)
    with pytest.raises(Refused) as caught:
        async with storage.disposable_server(binaries, run_directory / "pg"):
            pytest.fail("handed out another server")
    assert caught.value.reason is Reason.WRONG_SERVER
    assert not (run_directory / "pg").exists()


async def test_server_creation_has_its_own_session(run_directory: Path) -> None:
    """A terminal interrupt must not reach ``initdb`` directly."""
    seen = run_directory / "seen"
    program = run_directory / "initdb"
    program.write_text(
        f"#!{sys.executable}\nimport os\n"
        f"open({str(seen)!r}, 'w').write(str(os.getsid(0) == os.getpid()))\nraise SystemExit(1)\n"
    )
    program.chmod(0o700)
    with pytest.raises(subprocess.CalledProcessError):
        async with storage.disposable_server(run_directory, run_directory / "pg"):
            pytest.fail("started")
    assert seen.read_text() == "True"


async def test_socket_path_too_long_is_refused_before_starting(run_directory: Path) -> None:
    folder = run_directory / ("x" * 100)
    with pytest.raises(Refused) as caught:
        async with storage.disposable_server(Path("/absent"), folder):
            pytest.fail("started")
    assert caught.value.reason is Reason.SOCKET_PATH and not folder.exists()


async def test_vault_schema_uses_the_production_definition(
    run_directory: Path, pg_dsn: str
) -> None:
    async with storage.disposable_server(vector_postgres_bin(), run_directory / "pg") as server:
        await server.create_vault("sample_vault")
        async with server.pool("sample_vault") as pool, pool.connection() as conn:
            found = await conn.execute("SELECT count(*) FROM chunks")
            assert await found.fetchone() == (0,)


async def test_recovery_stops_only_the_server_of_that_run(run_directory: Path) -> None:
    binaries = postgres_bin()
    async with storage.disposable_server(binaries, run_directory / "kept"):
        kept = storage.server_pid(run_directory / "kept")
        abandoned = run_directory / "gone"
        (abandoned / "data").mkdir(parents=True)
        (abandoned / "data" / "postmaster.pid").write_text(f"{kept}\n")
        assert storage.server_pid(abandoned) is None
        storage.stop_abandoned(abandoned)
        assert not abandoned.exists()
        os.kill(kept, 0)
        assert storage.server_pid(run_directory / "kept") == kept


def test_recovery_removes_data_only_after_the_server_has_gone(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = run_directory / "pg"
    folder.mkdir()
    seen = iter([7, 7, 7, None])
    present = []

    def server_pid(path: Path) -> int | None:
        present.append(path.exists())
        return next(seen)

    monkeypatch.setattr(storage, "server_pid", server_pid)
    monkeypatch.setattr(storage.os, "kill", lambda pid, sent: None)
    storage.stop_abandoned(folder)
    assert present == [True] * 4 and not folder.exists()


def test_recovery_stops_an_orphaned_server(run_directory: Path) -> None:
    binaries, folder = postgres_bin(), run_directory / "pg"
    folder.mkdir(mode=0o700)
    data = folder / "data"
    subprocess.run(
        [binaries / "initdb", "-D", data, "-U", "evaluation", "--auth=trust", "--no-sync"],
        check=True,
        capture_output=True,
        env=os.environ | {"LC_ALL": "C"},
    )
    server = subprocess.Popen(
        [binaries / "postgres", "-D", data, "-k", folder, "-h", ""],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=os.environ | {"LC_ALL": "C"},
    )
    try:
        for _ in range(200):
            if storage.server_pid(folder) == server.pid:
                break
            time.sleep(0.05)
        assert storage.server_pid(folder) == server.pid
        storage.stop_abandoned(folder)
        assert server.wait(timeout=10) == 0 and not folder.exists()
    finally:
        if server.poll() is None:
            # Killing it outright would leak its shared memory segment.
            server.send_signal(signal.SIGQUIT)
            server.wait()


# Invented: no real segment has these ids, so a sweep that finds a record left by
# a killed test cannot act on one.
_MACOS = """IPC status from <running system> as of Tue Dec 29 13:30:16 2026
T     ID     KEY        MODE       OWNER    GROUP NATTCH
Shared Memory:
m 131071 0x0badc0de --rw-------    owner    staff     10
m 196607 0x0badcafe --rw-------    owner    staff      0

"""
_LINUX = """
------ Shared Memory Segments --------
key        shmid      owner      perms      bytes      nattch     status
0x0badc0de 131071     owner      600        56         10
0x0badcafe 196607     owner      600        56         0          dest

"""


@pytest.mark.parametrize("listing", [_MACOS, _LINUX], ids=["macos", "linux"])
@pytest.mark.parametrize(
    ("key", "segment", "expected"),
    [
        (0x0BADC0DE, 131071, 10),
        (0x0BADCAFE, 196607, 0),
        (0x0BADCAFE, 131071, None),  # the id was reused by another key
        (0x0BADCAFE, 65535, None),
    ],
)
def test_memory_is_matched_by_key_and_id(
    monkeypatch: pytest.MonkeyPatch, listing: str, key: int, segment: int, expected: int | None
) -> None:
    monkeypatch.setattr(storage, "_memory_listing", lambda: listing)
    assert storage.memory_attachments(key, segment) == expected


def test_large_keys_and_ids_are_still_matched(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both are signed: the record widens a negative one, and a listing shows its key as hex."""
    _crashed(run_directory / "pg", f"{2**64 - 0x65432110} {2**64 - 65000}")
    listing = _MACOS.replace(" 196607 0x0badcafe", " -65000 0x9abcdef0")
    monkeypatch.setattr(storage, "_memory_listing", lambda: listing)
    recorded = storage.recorded_memory(run_directory / "pg")
    assert recorded == (-0x65432110, -65000)
    assert storage.memory_attachments(*recorded) == 0


@pytest.mark.parametrize("listing", ["", "ipcs: not permitted", _LINUX.replace("nattch", "other")])
def test_unreadable_memory_listing_is_refused(
    monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    monkeypatch.setattr(storage, "_memory_listing", lambda: listing)
    with pytest.raises(Refused) as caught:
        storage.memory_attachments(1, 1)
    assert caught.value.reason is Reason.SERVER_MEMORY


def _crashed(folder: Path, seventh: str) -> Path:
    """The record a server leaves when it is killed; its process id is unused."""
    (folder / "data").mkdir(parents=True)
    record = folder / "data" / "postmaster.pid"
    record.write_text(f"999999999\n{folder}/data\n1\n5432\n{folder}\n\n{seventh}\nready\n")
    return record


def test_data_is_kept_while_its_memory_is_attached(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A surviving child of a dead server can still be writing."""
    record = _crashed(run_directory / "pg", f"{0x0BADC0DE}    131071")
    released = []
    monkeypatch.setattr(storage, "_memory_listing", lambda: _MACOS)
    monkeypatch.setattr(storage, "_remove_memory", released.append)
    monkeypatch.setattr(storage, "_PATIENCE", 0.2)
    with pytest.raises(Refused) as caught:
        storage.stop_abandoned(run_directory / "pg")
    assert caught.value.reason is Reason.SERVER_MEMORY
    assert record.exists() and released == []


def test_only_the_recorded_memory_is_released(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _crashed(run_directory / "pg", f"{0x0BADCAFE}     196607")
    listing, released = [_MACOS], []

    def remove(segment: int) -> None:
        released.append((segment, (run_directory / "pg").exists()))
        listing[0] = "\n".join(line for line in _MACOS.splitlines() if " 196607 " not in line)

    monkeypatch.setattr(storage, "_memory_listing", lambda: listing[0])
    monkeypatch.setattr(storage, "_remove_memory", remove)
    storage.stop_abandoned(run_directory / "pg")
    assert released == [(196607, True)] and not (run_directory / "pg").exists()


def test_memory_that_cannot_be_released_keeps_the_data(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _crashed(run_directory / "pg", f"{0x0BADCAFE}     196607")
    monkeypatch.setattr(storage, "_memory_listing", lambda: _MACOS)
    monkeypatch.setattr(storage, "_remove_memory", lambda segment: None)
    with pytest.raises(Refused):
        storage.stop_abandoned(run_directory / "pg")
    assert record.exists()


@pytest.mark.parametrize("seventh", ["not numbers", "1", "1 2 3"])
def test_unreadable_memory_record_keeps_the_data(run_directory: Path, seventh: str) -> None:
    record = _crashed(run_directory / "pg", seventh)
    with pytest.raises(Refused):
        storage.stop_abandoned(run_directory / "pg")
    assert record.exists()


def test_data_from_before_a_restart_is_removed(
    run_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart clears shared memory but not the record of it."""
    _crashed(run_directory / "pg", f"{0x0BADC0DE}    65535")
    released = []
    monkeypatch.setattr(storage, "_memory_listing", lambda: _MACOS)
    monkeypatch.setattr(storage, "_remove_memory", released.append)
    storage.stop_abandoned(run_directory / "pg")
    # The id may belong to another program by now.
    assert not (run_directory / "pg").exists() and released == []
