"""Invented inputs and process helpers for the private evaluation tests.

Run as a module, this is the shipped command with extra experiments registered,
so a subprocess can exercise a crash, a slow run or an attempted escape through
the same entry point an operator uses.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import resource
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import warnings
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from tests.helpers.pg_isolation import derive_reader_role

ROOT = Path(__file__).resolve().parents[2]

#: Planted in every private input. None may appear outside the output root.
SENTINELS = {
    "reviewer": "zz-reviewer-heron",
    "query": "zz-query-lantern",
    "title": "zz-title-harbor",
    "password": "zz-password-granite",
    "crash": "zz-crash-ember",
    "path": "zz-path-willow",
}

DOCUMENTS = {
    "00000001_alpha": "current",
    "00000002_beta": "current",
    "00000003_gamma": "retired",
}


def postgres_bin() -> Path:
    """Directory holding the server programs; required on the hosted runner."""
    candidates = [Path(p).parent for p in [shutil.which("initdb")] if p]
    candidates += sorted(Path("/usr/lib/postgresql").glob("*/bin"), reverse=True)
    for folder in candidates:
        folder = (folder / "initdb").resolve().parent
        if (folder / "initdb").is_file() and (folder / "postgres").is_file():
            return folder
    if os.environ.get("GITHUB_ACTIONS"):
        pytest.fail("the hosted runner must supply PostgreSQL server programs")
    pytest.skip("PostgreSQL server programs are not installed")


def vector_postgres_bin() -> Path:
    """The same directory, for a server that must hold a vault schema."""
    folder = postgres_bin()
    shared = subprocess.check_output(
        [folder / "pg_config", "--sharedir"], timeout=10, text=True
    ).strip()
    missing = [
        name
        for name in ("vector", "pgstattuple")
        if not (Path(shared) / "extension" / f"{name}.control").is_file()
    ]
    if missing and os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(f"the hosted runner's PostgreSQL lacks {', '.join(missing)}")
    if missing:
        pytest.skip(f"these server programs lack {', '.join(missing)}")
    return folder


_TEMPORARY = Path("/tmp").resolve()
_PREFIX = "pe-"

#: Locked by the process that owns a directory for as long as it runs.
MARKER = ".owner"


@contextmanager
def short_directory(base: Path = _TEMPORARY) -> Iterator[Path]:
    """A physical directory outside any checkout, short enough for a socket path.

    A killed process cannot remove it, but the system releases its lock, which
    is how :func:`sweep_abandoned_directories` knows that nobody owns it.
    """
    folder = Path(tempfile.mkdtemp(prefix=_PREFIX, dir=base))
    pending = folder / (MARKER + ".new")
    owner = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        # Locked before it has its name, so a sweep never finds it unlocked.
        fcntl.flock(owner, fcntl.LOCK_EX)
        pending.rename(folder / MARKER)
        try:
            yield folder
        finally:
            _remove_marked(folder)
    finally:
        os.close(owner)


def _remove_marked(folder: Path) -> None:
    """Remove the marker last, so that an interrupted removal can be repeated."""
    for path in folder.iterdir():
        if path.name == MARKER:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    (folder / MARKER).unlink()
    folder.rmdir()


def sweep_abandoned_directories(base: Path = _TEMPORARY) -> list[Path]:
    """Stop the servers killed runs left behind and remove their directories.

    Only a directory carrying an unlocked marker is touched. One that cannot be
    reclaimed safely is kept, with a warning. Returns the directories removed.
    """
    removed = []
    for folder in sorted(base.glob(_PREFIX + "*")):
        try:
            found = folder.lstat()
            if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
                continue
            owner = os.open(folder / MARKER, os.O_RDWR | os.O_NOFOLLOW)
        except OSError:
            # No marker, or its owner has just removed it.
            continue
        try:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(owner).st_nlink:
                _reclaim(folder)
                removed.append(folder)
        except BlockingIOError:
            continue
        except Exception as exc:  # noqa: BLE001 -- must not stop the tests
            warnings.warn(f"kept abandoned test directory {folder}: {exc}", stacklevel=2)
        finally:
            os.close(owner)
    return removed


def _reclaim(folder: Path) -> None:
    from scripts.private_evaluation import storage

    servers = [record.parent.parent for record in folder.rglob("data/postmaster.pid")]
    known = {storage.server_pid(server) for server in servers}
    shown = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True
    ).stdout
    for line in shown.splitlines():
        pid, _, command = line.strip().partition(" ")
        # Its name is random, so it identifies the directory however it is spelled.
        if folder.name in command and int(pid) not in known:
            raise RuntimeError(f"another process ({pid}) still uses it")
    for server in servers:
        storage.stop_abandoned(server)
    _remove_marked(folder)


def settings(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "format": 1,
        "source": {
            "host": "localhost",
            "port": 5432,
            "user": "reader",
            "database": "sample",
            "sslmode": "disable",
        },
        "vault": "sample_vault",
        "lifecycle_states": ["current"],
        "population": "all",
        "experiment": "population-check",
        "parameters": {},
        "model": None,
        "postgres_bin": "/usr/bin",
    }
    value.update(changes)
    return value


def queries(*rows: dict[str, Any]) -> dict[str, Any]:
    return {
        "queries": list(rows)
        or [
            {"id": "q1", "text": SENTINELS["query"], "targets": ["00000001_alpha"]},
            {"id": "q2", "text": SENTINELS["query"], "targets": ["00000003_gamma"]},
        ]
    }


def private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700)
    path.chmod(0o700)
    return path


def put(path: Path, value: object) -> None:
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    path.write_bytes(data)
    path.chmod(0o600)


def environment(**extra: str) -> dict[str, str]:
    """This process's environment without the hosted-runner markers."""
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS")}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


def command(
    *args: object, env: Mapping[str, str] | None = None, cwd: Path = ROOT, timeout: float = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tests.helpers.private_evaluation", *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
        env=dict(env or environment()),
        cwd=cwd,
        timeout=timeout,
    )


@dataclass(frozen=True)
class InventedSource:
    """A vault of invented rows and a login that can only read it."""

    dsn: str
    vault: str
    role: str

    @property
    def source(self) -> dict[str, Any]:
        found = conninfo_to_dict(self.dsn)
        return {
            "host": found["host"],
            "port": int(found.get("port") or 5432),
            "user": self.role,
            "database": found["dbname"],
            "sslmode": "disable",
        }

    def admin(self, statement: str, *names: str) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            conn.execute(sql.SQL(statement).format(*map(sql.Identifier, names)))


@contextmanager
def invented_source(dsn: str) -> Iterator[InventedSource]:
    """Provision the vault and role in the suite's throwaway database."""
    from sage.storage.postgres.schema import assert_disposable_target, bootstrap_schema

    vault = assert_disposable_target("sage_test_" + os.urandom(4).hex())
    made = InventedSource(dsn, vault, derive_reader_role())

    async def provision() -> None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
            await bootstrap_schema(conn, schema=vault)

    config = {
        "vault": {"id": vault},
        "lifecycle": {"states": [{"value": v} for v in ("current", "retired", "unused")]},
    }
    asyncio.run(provision())
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            name = sql.Identifier(vault)
            conn.execute(
                sql.SQL("INSERT INTO {}.vault_config (config) VALUES (%s)").format(name),
                (json.dumps(config),),
            )
            for key, state in DOCUMENTS.items():
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {}.documents (id, title, source_type, source_path, "
                        "lifecycle_status, source_content_hash, adapter_version, created_by, "
                        "created_at, last_modified_by, updated_at) "
                        "VALUES (%s, %s, 'markdown', 'x', %s, %s, '1', 'x', 'x', 'x', 'x')"
                    ).format(name),
                    (key, SENTINELS["title"], state, "sha256:" + key),
                )
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(made.role), sql.Literal(SENTINELS["password"])
                )
            )
        made.admin("GRANT USAGE ON SCHEMA {} TO {}", vault, made.role)
        made.admin("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}", vault, made.role)
        yield made
    finally:
        made.admin("DROP SCHEMA IF EXISTS {} CASCADE", vault)
        with psycopg.connect(dsn, autocommit=True) as conn:
            if conn.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (made.role,)).fetchone():
                made.admin("DROP OWNED BY {}", made.role)
                made.admin("DROP ROLE {}", made.role)


def _register() -> None:
    from scripts.private_evaluation import experiments
    from scripts.private_evaluation.experiments import RunContext

    async def crash(context: RunContext) -> None:
        os.write(2, SENTINELS["crash"].encode())
        print(SENTINELS["crash"])
        raise RuntimeError(SENTINELS["crash"])

    async def wait(context: RunContext) -> None:
        Path("waiting").touch()
        await asyncio.sleep(120)

    async def steady(context: RunContext) -> None:
        """Receive a signal between two statements that must not be separated."""
        os.kill(os.getpid(), signal.SIGTERM)
        Path("undivided").touch()
        await asyncio.sleep(120)

    async def stubborn(context: RunContext) -> None:
        """Lose the first request to stop, then finish normally."""
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            await asyncio.sleep(120)
        except asyncio.CancelledError:
            await finish(context)

    async def forget(context: RunContext) -> None:
        context.log.scored(context.queries[0]["id"], {})

    async def escape(context: RunContext) -> None:
        await context.source._SourceReader__conn.execute("COMMIT")
        for row in context.queries:
            context.log.scored(row["id"], {})

    async def configuration(context: RunContext) -> None:
        from sage.mcp_init import load_stack_config_or_default
        from sage.vault_source_binding import build_stack_vault_source_store

        host = load_stack_config_or_default().postgres.host
        store = build_stack_vault_source_store(load_stack_config_or_default())
        Path("unprotected").touch()
        found = {
            "host": host,
            "pghost": os.environ["PGHOST"],
            "scratch": context.server.host,
            "vaults": str(store._vault_root),
            "home": str(Path.home()),
            "inherited": os.environ.get("SAGE_PG_PASSWORD"),
            "mode": Path("unprotected").stat().st_mode & 0o777,
            "core": list(resource.getrlimit(resource.RLIMIT_CORE)),
        }
        for row in context.queries:
            context.log.scored(row["id"], found)

    async def tamper(context: RunContext) -> None:
        Path(context.settings.parameters["path"]).write_text('{"queries": [{"id": "other"}]}')
        await finish(context)

    async def finish(context: RunContext) -> None:
        for row in context.queries:
            context.log.scored(row["id"], {})

    async def late(context: RunContext) -> None:
        """Signal the run right after it has recorded its own completion."""
        from scripts.private_evaluation import evidence

        original = evidence.complete

        def complete(*args: Any) -> None:
            original(*args)
            os.kill(os.getpid(), signal.SIGTERM)

        evidence.complete = complete
        await finish(context)

    async def closing(context: RunContext) -> None:
        """Signal the run while it writes its manifest, before it is complete."""
        from scripts.private_evaluation import evidence

        original = evidence.software

        def software() -> dict[str, Any]:
            os.kill(os.getpid(), signal.SIGTERM)
            return original()

        evidence.software = software
        await finish(context)

    async def teardown(context: RunContext) -> None:
        """Signal the run at each step of removing the server."""
        from scripts.private_evaluation import storage

        for owner, name in ((storage, "_stop"), (storage.shutil, "rmtree")):
            original = getattr(owner, name)

            def step(*args: Any, original: Any = original, **options: Any) -> None:
                os.kill(os.getpid(), signal.SIGTERM)
                original(*args, **options)

            setattr(owner, name, step)
        if context.settings.parameters.get("crash"):
            raise RuntimeError(SENTINELS["crash"])
        await finish(context)

    async def repeated(context: RunContext) -> None:
        """Signal the run, and signal it again as it stops the server."""
        await teardown(context)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(120)

    for run in (
        crash,
        wait,
        forget,
        escape,
        configuration,
        finish,
        tamper,
        late,
        teardown,
        closing,
        repeated,
        steady,
        stubborn,
    ):
        experiments.REGISTRY[run.__name__] = run


if __name__ == "__main__":
    from scripts.private_evaluation.__main__ import main

    _register()
    sys.exit(main())
