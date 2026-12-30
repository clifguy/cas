"""One read-only view of the source, and one server that exists to be written to."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from sage.storage.postgres.login_rights import excess_rights
from sage.storage.postgres.pool import pool_from_conninfo
from sage.storage.postgres.schema import bootstrap_schema

from . import interruption
from .custody import digest, encode
from .refusals import Reason, Refused
from .settings import Settings

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

#: Shortest socket address limit among supported systems, including its final NUL.
_SOCKET_LIMIT = 104
_SERVER_USER = "evaluation"
_SERVER_PORT = 5432

#: Seconds to wait for a dead server's children to let go of its memory.
_PATIENCE = 10.0


class SnapshotIdentity(NamedTuple):
    """What distinguishes one source transaction from any that might replace it."""

    started: str
    snapshot: str
    backend: int
    isolation: str
    read_only: str


_IDENTITY = """
SELECT transaction_timestamp()::text, pg_current_snapshot()::text, pg_backend_pid(),
       current_setting('transaction_isolation'), current_setting('transaction_read_only')
"""

# Asked of the login itself, since a role setting can hide the login's own rights
# behind another role.
_RIGHTS = excess_rights("session_user")


class SourceReader:
    """The only handle an experiment gets on the source."""

    def __init__(self, conn: psycopg.AsyncConnection, identity: SnapshotIdentity) -> None:
        self.__conn = conn
        self.identity = identity

    async def fetch(
        self, query: str | sql.Composable, parameters: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        """Run one query.

        The server declares a cursor for it, and a cursor accepts a single
        query only. Ending the transaction or writing is an error, so the
        snapshot cannot be left from here.
        """
        async with self.__conn.cursor("evaluation", row_factory=dict_row) as cursor:
            await cursor.execute(query, parameters)
            return await cursor.fetchall()


async def _identify(conn: psycopg.AsyncConnection) -> SnapshotIdentity:
    return SnapshotIdentity(*await (await conn.execute(_IDENTITY)).fetchone())


@asynccontextmanager
async def open_source(settings: Settings, password: str | None) -> AsyncIterator[SourceReader]:
    """Hold one snapshot for the whole run and prove it was never exchanged."""
    arguments = settings.source.connection_arguments(password)
    with interruption.allowed():
        connection = await psycopg.AsyncConnection.connect(**arguments, autocommit=True)
    async with connection as conn:
        with interruption.allowed():
            await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            identity = await _identify(conn)
            if (identity.isolation, identity.read_only) != ("repeatable read", "on"):
                raise Refused(Reason.SNAPSHOT_LOST)
            for check, reason in (
                (_RIGHTS.administers, Reason.SOURCE_ADMINISTERS),
                (_RIGHTS.can_create, Reason.SOURCE_CAN_CREATE),
                (_RIGHTS.can_write, Reason.SOURCE_CAN_WRITE),
            ):
                if (await (await conn.execute(check)).fetchone())[0]:
                    raise Refused(reason)
        yield SourceReader(conn, identity)
        with interruption.allowed():
            if await _identify(conn) != identity:
                raise Refused(Reason.SNAPSHOT_LOST)
            await conn.execute("ROLLBACK")


@dataclass(frozen=True)
class Population:
    documents: list[dict[str, Any]]
    vault_config_sha256: str
    server_version: str


async def resolve_population(reader: SourceReader, settings: Settings) -> Population:
    """Read exactly the selected documents, or refuse. Nothing is dropped quietly."""
    vault = sql.Identifier(settings.vault)
    found = await reader.fetch(
        "SELECT to_regclass(format('%%I.vault_config', %s::text)) IS NOT NULL AS present,"
        " current_setting('server_version') AS version",
        (settings.vault,),
    )
    if not found[0]["present"]:
        raise Refused(Reason.UNKNOWN_VAULT)
    rows = await reader.fetch(sql.SQL("SELECT config FROM {}.vault_config").format(vault))
    if len(rows) != 1:
        raise Refused(Reason.UNKNOWN_VAULT)
    config = rows[0]["config"]
    if not set(settings.lifecycle_states) <= {s["value"] for s in config["lifecycle"]["states"]}:
        raise Refused(Reason.UNKNOWN_STATE)
    documents = await reader.fetch(
        sql.SQL(
            "SELECT id, lifecycle_status, source_content_hash, stored_content_hash,"
            " adapter_version, version_token, processing_coverage FROM {}.documents"
            " WHERE lifecycle_status = ANY(%s) AND (%s::text[] IS NULL OR id = ANY(%s))"
            ' ORDER BY id COLLATE "C"'
        ).format(vault),
        (
            list(settings.lifecycle_states),
            None if settings.population is None else list(settings.population),
            None if settings.population is None else list(settings.population),
        ),
    )
    if settings.population is not None and {d["id"] for d in documents} != set(settings.population):
        raise Refused(Reason.UNKNOWN_DOCUMENT)
    if not documents:
        raise Refused(Reason.EMPTY_POPULATION)
    return Population(documents, digest(encode(config)), found[0]["version"])


class Locale(NamedTuple):
    provider: str
    collate: str
    ctype: str
    locale: str | None
    rules: str | None


async def source_locale(reader: SourceReader) -> Locale:
    # PostgreSQL 17 renamed daticulocale to datlocale.
    rows = await reader.fetch("""
        SELECT datlocprovider AS provider, datcollate AS collate_name, datctype AS ctype,
               COALESCE(to_jsonb(d)->>'datlocale', to_jsonb(d)->>'daticulocale') AS locale,
               daticurules AS rules
        FROM pg_database d WHERE datname = current_database()
    """)
    (row,) = rows
    return Locale(row["provider"], row["collate_name"], row["ctype"], row["locale"], row["rules"])


def _other_spelling(name: str) -> str:
    return re.sub(r"(?i)\.utf-?8(?=@|$)", lambda m: ".utf8" if "-" in m[0] else ".UTF-8", name)


def _creation(name: str, locale: Locale) -> sql.Composed:
    provider = {"c": "libc", "i": "icu", "b": "builtin"}.get(locale.provider)
    if provider is None:
        raise Refused(Reason.SOURCE_LOCALE)
    query = sql.SQL(
        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER {} "
        "LC_COLLATE {} LC_CTYPE {}"
    ).format(
        sql.Identifier(name),
        sql.Literal(provider),
        sql.Literal(locale.collate),
        sql.Literal(locale.ctype),
    )
    if provider == "icu":
        query += sql.SQL(" ICU_LOCALE {}").format(sql.Literal(locale.locale))
        if locale.rules is not None:
            query += sql.SQL(" ICU_RULES {}").format(sql.Literal(locale.rules))
    elif provider == "builtin":
        query += sql.SQL(" BUILTIN_LOCALE {}").format(sql.Literal(locale.locale))
    return query


@dataclass(frozen=True)
class DisposableServer:
    """Connections to the run's own server. No other writable target exists."""

    host: str
    conninfo: str
    version: str

    async def connect(self) -> psycopg.AsyncConnection:
        return await psycopg.AsyncConnection.connect(self.conninfo, autocommit=True)

    async def create_database(self, name: str, locale: Locale) -> DisposableServer:
        """Create a separate database using the source's sorting and character rules."""
        alternate = locale._replace(
            collate=_other_spelling(locale.collate), ctype=_other_spelling(locale.ctype)
        )
        # Depending on server version, an unknown libc name can report
        # wrong_object_type instead of invalid_parameter_value.
        unknown = (psycopg.errors.InvalidParameterValue, psycopg.errors.WrongObjectType)
        async with await self.connect() as conn:
            try:
                await conn.execute(_creation(name, locale))
            except psycopg.Error as exc:
                if not isinstance(exc, unknown) or alternate == locale:
                    raise Refused(Reason.SOURCE_LOCALE) from exc
                try:
                    await conn.execute(_creation(name, alternate))
                except psycopg.Error as second:
                    raise Refused(Reason.SOURCE_LOCALE) from second
        return replace(self, conninfo=make_conninfo(self.conninfo, dbname=name))

    async def clone(self, name: str) -> DisposableServer:
        """Copy this database after its last connection closes."""
        from psycopg.conninfo import conninfo_to_dict

        template = conninfo_to_dict(self.conninfo)["dbname"]
        admin = replace(self, conninfo=make_conninfo(self.conninfo, dbname="postgres"))
        async with await admin.connect() as conn:
            await conn.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(name), sql.Identifier(template)
                )
            )
        return replace(self, conninfo=make_conninfo(self.conninfo, dbname=name))

    async def create_vault(self, name: str) -> None:
        """Create a vault schema from the production definition."""
        async with await self.connect() as conn:
            await bootstrap_schema(conn, schema=name)

    @asynccontextmanager
    async def pool(self, vault: str) -> AsyncIterator[AsyncConnectionPool]:
        async with pool_from_conninfo(self.conninfo, search_path=f"{vault},public") as pool:
            yield pool


def _server_conninfo(folder: Path) -> str:
    return make_conninfo(
        host=str(folder),
        port=_SERVER_PORT,
        dbname="postgres",
        user=_SERVER_USER,
        passfile="/dev/null",  # noqa: S106 -- names no secret; disables the default file
        connect_timeout=2,
    )


def stack_configuration(folder: Path) -> dict[str, Any]:
    """The SAGE stack settings that resolve to this run's server."""
    return {
        "storage_backend": "postgres",
        "postgres": {
            "host": str(folder),
            "port": _SERVER_PORT,
            "database": "postgres",
            "user": _SERVER_USER,
        },
    }


def server_pid(folder: Path) -> int | None:
    """The server running on this folder's data, or ``None``.

    The recorded process id alone proves nothing: after a crash it may belong
    to an unrelated program, so the process must also name this data directory.
    """
    data = folder / "data"
    try:
        pid = int((data / "postmaster.pid").read_text().splitlines()[0])
    except FileNotFoundError, IndexError, ValueError:
        return None
    if pid <= 1:
        return None
    shown = subprocess.run(
        ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    _, _, options = shown.partition(" -D ")
    named, found, _ = options.partition(" -k ")
    try:
        # By identity: one directory can be spelled several ways.
        return pid if found and os.path.samefile(named, data) else None
    except OSError:
        return None


def _signed(value: int) -> int:
    """The 32-bit number that a program printed as unsigned, or widened first."""
    return (value + 2**31) % 2**32 - 2**31


def recorded_memory(folder: Path) -> tuple[int, int] | None:
    """The key and id of the shared memory recorded by this folder's server.

    A server removes the record when it stops in order, so one that remains
    after the process has gone means the server was killed.
    """
    try:
        lines = (folder / "data" / "postmaster.pid").read_text().splitlines()
    except FileNotFoundError:
        return None
    if len(lines) < 7:
        # Written before the server created any.
        return None
    try:
        key, segment = (_signed(int(field)) for field in lines[6].split())
    except ValueError:
        raise Refused(Reason.SERVER_MEMORY) from None
    return key, segment


def _memory_listing() -> str:
    # macOS shows how many processes are attached only on request.
    options = "-mo" if sys.platform == "darwin" else "-m"
    return subprocess.run(
        ["/usr/bin/ipcs", options],
        capture_output=True,
        text=True,
        check=False,
        env={"LC_ALL": "C"},
    ).stdout


def _remove_memory(segment: int) -> None:
    subprocess.run(["/usr/bin/ipcrm", "-m", str(segment)], capture_output=True, check=False)


def memory_attachments(key: int, segment: int) -> int | None:
    """How many processes use this shared memory, or ``None`` if it is gone.

    The system reuses ids, so the key must match as well.
    """
    columns: list[str] | None = None
    for line in _memory_listing().splitlines():
        fields = line.split()
        names = [{"id": "shmid"}.get(f.lower(), f.lower()) for f in fields]
        if {"key", "shmid", "nattch"} <= set(names):
            columns = names
        elif columns is not None and len(fields) > columns.index("nattch"):
            row = dict(zip(columns, fields, strict=False))
            try:
                found = _signed(int(row["key"], 16)), int(row["shmid"])
                attached = int(row["nattch"])
            except ValueError:
                raise Refused(Reason.SERVER_MEMORY) from None
            if found == (key, segment):
                return attached
    if columns is None:
        raise Refused(Reason.SERVER_MEMORY)
    return None


def _release_memory(folder: Path) -> None:
    """Release what a killed server could not, or refuse while it is in use.

    A server's children can outlive it and keep writing to its data. They stay
    attached to its memory for as long as they do.
    """
    recorded = recorded_memory(folder)
    if recorded is None:
        return
    deadline = time.monotonic() + _PATIENCE
    while attached := memory_attachments(*recorded):
        if time.monotonic() > deadline:
            raise Refused(Reason.SERVER_MEMORY)
        time.sleep(0.1)
    if attached is None:
        return
    _remove_memory(recorded[1])
    if memory_attachments(*recorded) is not None:
        raise Refused(Reason.SERVER_MEMORY)


def stop_abandoned(folder: Path) -> None:
    """Stop the server a killed run left behind, then remove its data.

    The data holds the only record of the server's shared memory, so it goes
    last. Repeating an interrupted call finishes it.
    """
    pid = server_pid(folder)
    if pid is not None:
        os.kill(pid, signal.SIGINT)
        deadline = time.monotonic() + 30
        while server_pid(folder) == pid:
            if time.monotonic() > deadline:
                raise RuntimeError("the abandoned server did not stop")
            time.sleep(0.1)
    _release_memory(folder)
    if folder.exists():
        shutil.rmtree(folder)


async def _identified(folder: Path, server: subprocess.Popen[bytes]) -> DisposableServer:
    """Wait for the server and confirm it is the one created in this folder."""
    conninfo = _server_conninfo(folder)
    deadline = time.monotonic() + 30
    while True:
        interruption.check()
        if server.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("the disposable server did not start")
        try:
            async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as conn:
                shown = await (
                    await conn.execute(
                        "SELECT current_setting('data_directory'),"
                        " current_setting('server_version')"
                    )
                ).fetchone()
        except psycopg.OperationalError:
            await asyncio.sleep(0.1)
            continue
        if shown[0] != str(folder / "data"):
            raise Refused(Reason.WRONG_SERVER)
        return DisposableServer(str(folder), conninfo, shown[1])


def _stop(server: subprocess.Popen[bytes]) -> None:
    if server.poll() is None:
        server.send_signal(signal.SIGINT)
        try:
            server.wait(timeout=30)
        except subprocess.TimeoutExpired:
            # Immediate shutdown still releases the server's shared memory.
            server.send_signal(signal.SIGQUIT)
            server.wait(timeout=30)


@asynccontextmanager
async def disposable_server(binaries: Path, folder: Path) -> AsyncIterator[DisposableServer]:
    """Create, serve and destroy a database reachable only through ``folder``."""
    if len(os.fsencode(folder / f".s.PGSQL.{_SERVER_PORT}")) >= _SOCKET_LIMIT:
        raise Refused(Reason.SOCKET_PATH)
    folder.mkdir(mode=0o700)
    # Without an explicit locale, macOS starts threads that PostgreSQL refuses.
    environment = os.environ | {"LC_ALL": "C"}
    server: subprocess.Popen[bytes] | None = None
    try:
        data = folder / "data"
        subprocess.run(
            [
                binaries / "initdb",
                "-D",
                data,
                "-U",
                _SERVER_USER,
                "--auth-local=trust",
                "--auth-host=reject",
                "--no-locale",
                "--encoding=UTF8",
                "--no-sync",
            ],
            check=True,
            env=environment,
            start_new_session=True,
        )
        # Their own sessions, so a terminal interrupt reaches only this process,
        # which then stops the server in order.
        server = subprocess.Popen(
            [binaries / "postgres", "-D", data, "-k", folder, "-h", "", "-p", str(_SERVER_PORT)],
            start_new_session=True,
            env=environment,
        )
        yield await _identified(folder, server)
    finally:
        if server is not None:
            _stop(server)
        # Reached only once the server has exited; never remove data in use.
        shutil.rmtree(folder)
