"""One server under test, with its own database and folders, stopped and removed after use."""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx
import psycopg
import yaml
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from tests.conftest import SENTINEL_PG_HOST
from tests.helpers.pg_isolation import (
    assert_disposable_database,
    create_extensions,
    derive_throwaway_dbname,
    drop_database,
    rewrite_dsn_dbname,
)

CHECKOUT: Final = Path(__file__).resolve().parents[2]
#: The commit every recording comes from. There is no option to change it.
VERSION_3: Final = "db87ae2fec45c8f7e5d7979973d8a7e27d0070e5"
VERSION_3_RELEASE: Final = "3.20.0"
#: The states in which no more work is due on a document.
FINAL_STATUSES: Final = frozenset({"abstraction_complete", "abstraction_skipped", "failed"})

_SCRIPT: Final = Path(__file__).with_name("stand_in_server.py")
_LISTENING: Final = re.compile(r"Uvicorn running on http://127\.0\.0\.1:(\d+)")
_START_LIMIT: Final = 120.0
_ANSWER_LIMIT: Final = 30.0
_POLL: Final = 0.005


class ServerFault(Exception):
    """The server under test did not start, answer or come to rest as it must."""


@dataclass(frozen=True)
class Build:
    """The build a server must report, known without asking it."""

    full: str
    release: str


@dataclass
class Checkout:
    """A tree of source code, and the build it must report."""

    root: Path
    build: Build
    #: Given to a tree that has no Git history to read its build from.
    stamp: dict[str, str] = field(default_factory=dict)


def _git(*arguments: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(CHECKOUT), *arguments], capture_output=True, text=True, timeout=60
    )
    if done.returncode != 0:
        raise ServerFault(f"git {arguments[0]} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def this_checkout() -> Checkout:
    """The code this test run belongs to, with its build as Git gives it."""
    commit = _git("rev-parse", "--short=7", "HEAD")
    if _git("status", "--porcelain", "--untracked-files=no"):
        commit += "-dirty"
    described = _git("describe", "--long", "--tags", "--match", "v*")
    parts = re.fullmatch(r"v(\d+)\.(\d+)(?:\.\d+)?-(\d+)-g[0-9a-f]+", described)
    if parts is None:
        raise ServerFault(f"Git describes this checkout as {described!r}, not by a release tag")
    release = ".".join(parts.groups())
    return Checkout(CHECKOUT, Build(f"{release}+{commit}", release))


@contextlib.contextmanager
def version_3() -> Iterator[Checkout]:
    """Version 3's own code, taken from Git into a folder outside the repository."""
    with tempfile.TemporaryDirectory(prefix="replay-v3-") as name:
        folder = Path(name).resolve()
        archive = folder / "source.tar"
        _git("archive", "--format=tar", f"--output={archive}", VERSION_3)
        root = folder / "source"
        with tarfile.open(archive) as tar:
            tar.extractall(root, filter="data")
        identity = VERSION_3[:7]
        yield Checkout(
            root,
            Build(f"{VERSION_3_RELEASE}+{identity}", VERSION_3_RELEASE),
            {"SAGE_BUILD_IDENTITY": identity, "SAGE_BUILD_VERSION": VERSION_3_RELEASE},
        )


def maintenance_dsn() -> str:
    """The server tests may create databases on. Never skips."""
    dsn = os.environ.get("SAGE_TEST_PG_DSN")
    if not dsn:
        raise ServerFault("SAGE_TEST_PG_DSN is not set; the replay check needs a test database")
    if not conninfo_to_dict(dsn).get("host"):
        raise ServerFault("SAGE_TEST_PG_DSN names no host; the replay check needs one")
    return dsn


class Databases:
    """Creates throwaway databases, and drops only those it created."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.created: list[str] = []

    def create(self) -> str:
        """A new database that sorts text the same on every system."""
        name = assert_disposable_database(derive_throwaway_dbname())
        statement = sql.SQL(
            "CREATE DATABASE {} TEMPLATE template0 LOCALE_PROVIDER builtin "
            "BUILTIN_LOCALE 'C.UTF-8' LOCALE 'C'"
        ).format(sql.Identifier(name))
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(statement)
        self.created.append(name)
        create_extensions(rewrite_dsn_dbname(self.dsn, name))
        return name

    def drop(self, name: str) -> None:
        """Drop ``name``, which must be on this object's record."""
        if name not in self.created:
            raise ServerFault(f"{name} was not created here and is not dropped")
        drop_database(self.dsn, name)
        self.created.remove(name)


@dataclass
class Server:
    """A running server and everything a run needs to know about it."""

    checkout: Checkout
    folder: Path
    started: datetime
    process: subprocess.Popen[str]
    control: int
    database: str
    database_host: str
    database_user: str
    dsn: str
    port: int = 0
    rest_limit: float = 60.0
    _heard: bytes = b""
    _conn: psycopg.Connection[Any] | None = None
    _http: httpx.Client | None = None

    @property
    def files(self) -> Path:
        """Where the source files of the run are."""
        return self.folder / "files"

    @property
    def vaults(self) -> Path:
        """The vault root."""
        return self.folder / "vaults"

    @property
    def home(self) -> Path:
        """The server's home folder."""
        return self.folder / "home"

    @property
    def address(self) -> str:
        """Where the server listens."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def http(self) -> httpx.Client:
        """A client for this server only."""
        if self._http is None:
            # A connection for each request: the server closes one after an internal error,
            # and the next request must not be sent into it.
            limits = httpx.Limits(max_keepalive_connections=0)
            self._http = httpx.Client(
                base_url=self.address, timeout=90, trust_env=False, limits=limits
            )
        return self._http

    @property
    def conn(self) -> psycopg.Connection[Any]:
        """A read-only connection to this run's database."""
        if self._conn is None:
            options = "-c default_transaction_read_only=on -c timezone=UTC"
            self._conn = psycopg.connect(self.dsn, autocommit=True, options=options)
        return self._conn

    def log(self) -> str:
        """Everything the server printed."""
        return (self.folder / "server.log").read_text(errors="replace")

    def fault(self, message: str) -> ServerFault:
        """An error that carries the end of the server's log."""
        return ServerFault(f"{message}\n--- end of the server's log ---\n{self.log()[-3000:]}")

    def hear(self, limit: float) -> dict[str, Any]:
        """The next line on the control channel. Raises rather than wait for ever."""
        end = time.monotonic() + limit
        while b"\n" not in self._heard:
            ready, _, _ = select.select([self.control], [], [], max(0.0, end - time.monotonic()))
            if not ready:
                raise self.fault("the server did not answer on its control channel")
            if not (more := os.read(self.control, 65536)):
                raise self.fault("the server stopped")
            self._heard += more
        line, _, self._heard = self._heard.partition(b"\n")
        answer = json.loads(line)
        if "error" in answer:
            raise self.fault(f"the server cannot say whether it is at rest: {answer['error']}")
        return answer

    def ask(self, question: str) -> dict[str, Any]:
        """Put one question to the control channel."""
        assert self.process.stdin is not None
        self.process.stdin.write(f"{question}\n")
        self.process.stdin.flush()
        return self.hear(_ANSWER_LIMIT)

    def put_caller_files_out_of_reach(self) -> None:
        """From now on the server offers upload and download recipes."""
        self.ask("remote")

    def fingerprint(self, vault_id: str) -> str:
        """The fingerprint of a vault's settings, without its ``sha256:``."""
        return self.ask("state")["fingerprints"][vault_id].removeprefix("sha256:")

    def unfinished(self) -> list[str]:
        """Every stored document that has no final status, with the status it has."""
        schemas = self.conn.execute(
            "SELECT table_schema FROM information_schema.columns "
            "WHERE table_name = 'documents' AND column_name = 'pipeline_status'"
        ).fetchall()
        found: list[str] = []
        for (schema,) in schemas:
            rows = self.conn.execute(
                sql.SQL("SELECT id, pipeline_status FROM {}").format(
                    sql.Identifier(schema, "documents")
                )
            )
            found += [f"{i} is {status}" for i, status in rows if status not in FINAL_STATUSES]
        return found

    def settle(self) -> None:
        """Wait until no work is claimed or running and every document has a final status.

        Both are needed. The claim on a document is released after its final status
        is written, so the status alone is too early. And a claim can be released on
        a document that never gets a final status, so the claim alone hides a fault.
        """
        end = time.monotonic() + self.rest_limit
        while True:
            busy = self.ask("state")["busy"]
            unfinished = self.unfinished()
            if not busy and not unfinished:
                return
            if time.monotonic() > end:
                raise self.fault(
                    f"the server did not come to rest in {self.rest_limit:g} s: {busy} at work; "
                    f"without a final status: {', '.join(unfinished) or 'none'}"
                )
            time.sleep(_POLL)

    def stop(self) -> None:
        """Stop this process, and no other."""
        if self._http is not None:
            self._http.close()
        if self._conn is not None:
            self._conn.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(30)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(30)
        if self.process.stdin is not None:
            self.process.stdin.close()
        os.close(self.control)


def _merge(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def _start(
    checkout: Checkout,
    folder: Path,
    database: str,
    dsn: str,
    extra_config: Mapping[str, Any],
    planted_fault: str | None,
    port: int,
) -> Server:
    """Start the process; the caller stops it."""
    with psycopg.connect(dsn) as conn:
        host, user, pg_port = conninfo_to_dict(dsn)["host"], conn.info.user, conn.info.port
        password = conn.info.password
    for name in ("files", "vaults", "home"):
        (folder / name).mkdir()
    settings = {
        "storage_backend": "postgres",
        "postgres": {
            "host": host,
            "port": pg_port,
            "user": user,
            "database": database,
            "extensions": ["vector", "pgstattuple"],
        },
    }
    (folder / "stack.yaml").write_text(yaml.safe_dump(_merge(settings, extra_config)))
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("SAGE_", "PG"))}
    listen, tell = os.pipe()
    environment |= {
        # A setting that names no host then fails, and never reaches a local default.
        "PGHOST": SENTINEL_PG_HOST,
        "PYTHONPATH": str(checkout.root),
        "HOME": str(folder / "home"),
        "TZ": "UTC",
        "SAGE_CONFIG_PATH": str(folder / "stack.yaml"),
        "REPLAY_CONTROL_FD": str(tell),
        **checkout.stamp,
    }
    if password:
        environment["SAGE_PG_PASSWORD"] = password
    if planted_fault is not None:
        (folder / "planted_fault.py").write_text(planted_fault)
        environment["REPLAY_PLANTED_FAULT"] = str(folder / "planted_fault.py")
    started = datetime.now(UTC)
    command = [sys.executable, "-P", str(_SCRIPT), "--vault-root", str(folder / "vaults")]
    try:
        with (folder / "server.log").open("w") as log:
            process = subprocess.Popen(
                [*command, "--port", str(port)],
                env=environment,
                cwd=folder,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                pass_fds=(tell,),
                text=True,
            )
    except BaseException:
        os.close(listen)
        raise
    finally:
        os.close(tell)
    return Server(checkout, folder, started, process, listen, database, str(host), str(user), dsn)


def _await_start(server: Server) -> None:
    hello = server.hear(_START_LIMIT)
    source = Path(hello["sage"]).resolve()
    if not source.is_relative_to(server.checkout.root):
        raise server.fault(f"the server runs {source}, not {server.checkout.root}")
    expected = server.checkout.build
    if (hello["build"], hello["release"]) != (expected.full, expected.release):
        raise server.fault(
            f"the server reports build {hello['build']} and release {hello['release']}, "
            f"not {expected.full} and {expected.release}"
        )
    end = time.monotonic() + _START_LIMIT
    while (found := _LISTENING.search(server.log())) is None:
        if server.process.poll() is not None or time.monotonic() > end:
            raise server.fault("the server did not start")
        time.sleep(_POLL)
    server.port = int(found[1])


@contextlib.contextmanager
def running_server(
    checkout: Checkout,
    extra_config: Mapping[str, Any] | None = None,
    *,
    planted_fault: str | None = None,
    port: int = 0,
    rest_limit: float = 60.0,
) -> Iterator[Server]:
    """Run ``checkout`` on a port the system chooses, with a database of its own.

    Args:
        extra_config: Merged into the generated stack configuration.
        planted_fault: Python source run inside the server before it starts. Only
            tests of the check itself use it.
        port: 0 lets the system choose, so two servers cannot collide.
        rest_limit: Seconds the server may take to come to rest after a call.
    """
    databases = Databases(maintenance_dsn())
    server: Server | None = None
    with tempfile.TemporaryDirectory(prefix="replay-") as name:
        try:
            database = databases.create()
            server = _start(
                checkout,
                # On macOS the plain form is a link, and the server may report either.
                Path(name).resolve(),
                database,
                rewrite_dsn_dbname(databases.dsn, database),
                extra_config or {},
                planted_fault,
                port,
            )
            server.rest_limit = rest_limit
            _await_start(server)
            yield server
        finally:
            try:
                if server is not None:
                    server.stop()
            finally:
                for made in list(databases.created):
                    databases.drop(made)
