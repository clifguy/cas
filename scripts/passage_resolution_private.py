"""Single-owner evaluation. This module is entered only by the private CLI command."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from argparse import Namespace
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

from scripts import evaluate_passage_resolution as ev


def roots(source: Path, output: Path) -> tuple[Path, Path]:
    """Require physical, private directories. A worktree's .git can be a file."""
    for path in (source, output):
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_dir():
            raise ValueError("physical roots required")
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("owner-only directory required")
        for parent in (path, *path.parents):
            if os.path.lexists(parent / ".git") or all(
                os.path.lexists(parent / name) for name in ("HEAD", "objects", "refs")
            ):
                raise ValueError("repository")
    if (
        source == output
        or source in output.parents
        or output in source.parents
        or any(output.iterdir())
    ):
        raise ValueError("separate empty destination required")
    return source, output


def read_input(root: Path, name: str) -> bytes:
    with os.fdopen(os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("expected a private file")
        return f.read()


@contextmanager
def scratch() -> Iterator[str]:
    """Create a new local server. No caller-supplied writable DSN or network listener."""
    folder = tempfile.mkdtemp(dir=Path.cwd())
    server = None
    try:
        if len(os.fsencode(folder)) > 84 or any(c in folder for c in ",\n\r"):
            raise ValueError("use a short private path")
        data = Path(folder) / "data"
        subprocess.run(
            [
                "initdb",
                "-D",
                str(data),
                "-U",
                "evaluation",
                "--auth-local=trust",
                "--auth-host=reject",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
        )
        dsn = psycopg.conninfo.make_conninfo(
            host=folder, port=5432, dbname="postgres", user="evaluation", connect_timeout=2
        )
        server = subprocess.Popen(
            ["postgres", "-D", str(data), "-k", folder, "-h", "", "-p", "5432"]
        )
        try:
            deadline = time.monotonic() + 20
            while True:
                if server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("temporary database unavailable")
                try:
                    with psycopg.connect(dsn) as conn:
                        if conn.execute("SHOW data_directory").fetchone() != (str(data),):
                            raise RuntimeError("wrong server")
                        # Private tuning uses the same cosine operator as stored search.
                        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
                    break
                except psycopg.OperationalError:
                    time.sleep(0.1)
            yield dsn
        finally:
            if server.poll() is None:
                server.send_signal(signal.SIGINT)
                server.wait(timeout=30)
    finally:
        # Never remove a database while its server might still be using it.
        if server is None or server.poll() is not None:
            shutil.rmtree(folder)


@asynccontextmanager
async def snapshot(dsn: str) -> AsyncIterator[psycopg.AsyncConnection]:
    async with await ev.live_connection(dsn) as conn:
        await conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield conn


async def evaluate(settings: dict, cache: ev.VectorCache, scratch_dsn: str) -> None:
    queries = Path("queries.yaml")
    approval = Path("approval.json")
    frozen = Path("frozen.json")
    args = Namespace(
        queries=[queries], states=settings["states"], scratch_dsn=scratch_dsn, repeats=3
    )
    async with snapshot(settings["source_dsn"]) as live:
        isolation, read_only = await (
            await live.execute(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('transaction_read_only')"
            )
        ).fetchone()
        args.live_dsn = live
        tuned = await ev.run_tune(args, cache)
        ev._write_new(frozen, json.dumps(tuned, allow_nan=False))
        args.queries = queries
        args.split = "held_out"
        args.approval = approval
        args.frozen = frozen
        result = await ev.run_evaluate(args, cache)
        rows = await (
            await live.execute(
                "SELECT id, source_content_hash, adapter_version, processing_coverage "
                "FROM documents WHERE lifecycle_status=ANY(%s) ORDER BY id",
                (args.states,),
            )
        ).fetchall()
        result["source"] = rows
        result["vault_config"] = (
            await (await live.execute("SELECT config FROM vault_config")).fetchone()
        )[0]
    result["provenance"] = {
        "mode": "fresh",
        "isolation": isolation,
        "read_only": read_only,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "software_lock": ev._digest(Path(ev.__file__).resolve().parents[1] / "uv.lock"),
        "owner": settings["owner"],
        "deployment": settings["deployment"],
        "states": args.states,
        "model": cache.model,
        "harness": {p.name: ev._digest(p) for p in (Path(__file__), Path(ev.__file__))},
        "inputs": {p.name: ev._digest(p) for p in (queries, approval, frozen)},
        "repeats": args.repeats,
    }
    ev._write_new(Path("report.md"), ev.render_report([result]))
    ev._write_new(Path("results.json"), json.dumps(result, allow_nan=False))


def prepare(source: Path) -> dict:
    settings = json.loads(read_input(source, "settings.json"))
    fields = {"deployment", "owner", "source_dsn", "vault", "states"}
    if set(settings) != fields or not all(
        isinstance(settings[k], str) and settings[k].strip() for k in fields - {"states"}
    ):
        raise ValueError("missing or unexpected settings")
    connection = psycopg.conninfo.conninfo_to_dict(settings["source_dsn"])
    if (
        "service" in connection
        or "hostaddr" in connection
        or any(
            not connection.get(k, "").strip() or "," in connection[k]
            for k in ("host", "port", "user", "dbname")
        )
        or not connection["port"].isascii()
        or not connection["port"].isdigit()
        or not 1 <= int(connection["port"]) <= 65535
    ):
        raise ValueError("explicit single source connection required")
    states = settings["states"]
    if (
        not isinstance(states, list)
        or not states
        or not all(isinstance(v, str) and v for v in states)
    ):
        raise ValueError("explicit lifecycle population required")
    vault = ev.validate_schema_name(settings["vault"])
    from sage.storage.postgres.schema import refuse_reserved_schema

    refuse_reserved_schema(vault)
    if vault == "synthetic":
        raise ValueError("reserved collection")
    for name in ("queries.yaml", "approval.json"):
        with Path(name).open("xb") as f:
            f.write(read_input(source, name))
    queries = Path("queries.yaml")
    approval = Path("approval.json")
    record = json.loads(approval.read_text())
    if not all(
        isinstance(record.get(k), str) and record[k].strip() for k in ("approved_by", "approved_at")
    ) or not ev.load_held_out(queries, approval):
        raise ValueError("approval required")
    try:
        stamp = datetime.fromisoformat(record["approved_at"])
    except ValueError as exc:
        raise ValueError("invalid approval timestamp") from exc
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("UTC approval timestamp required")
    rows = ev.load_queries(queries)
    if not any(q.split == "tuning" for q in rows) or any(
        q.corpus != vault or q.split not in ("tuning", "held_out") for q in rows
    ):
        raise ValueError("one population with unique query ids required")
    return settings


def enter(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchdir(fd)
    finally:
        os.close(fd)
    if Path.cwd() != path:
        raise ValueError("directory changed")


def private_run(source: Path, output: Path) -> int:
    """Process boundary. Redirect native model and database output as well as Python."""
    redirected = False
    try:
        os.umask(0o077)
        roots(source, output)
        # Pin the destination before claiming a run. Never follow a link
        # substituted between the physical-path check and directory entry.
        enter(output)
        roots(source, output)
        Path("run").mkdir(mode=0o700)
        enter(output / "run")
        with open("diagnostics.log", "xb") as log:
            for fd in (1, 2):
                os.dup2(log.fileno(), fd)
        redirected = True
        settings = prepare(source)
        for key in list(os.environ):
            if key.startswith("PG"):
                del os.environ[key]
        tempfile.tempdir = str(Path.cwd())
        os.environ["TMPDIR"] = tempfile.tempdir
        os.environ["SQLITE_TMPDIR"] = tempfile.tempdir
        os.environ["HF_HUB_OFFLINE"] = "1"
        cache = ev.open_cache(Path("vectors.sqlite"), 4)
        with scratch() as dsn:
            asyncio.run(evaluate(settings, cache, dsn))
        ev._write_new(Path("complete"), ev._digest(Path("results.json")))
        return 0
    except Exception:
        if redirected:
            traceback.print_exc()
        else:
            print("Private evaluation failed.", file=sys.stderr)
        return 1
