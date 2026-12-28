"""Unit tests for the cloud Postgres role/extension bootstrap (CAS-ADR-042).

Exercises ``sage.storage.postgres.cloud_bootstrap`` -- the idempotent, in-VNet
bootstrap an operator (or a deploy job) runs once per environment as the server's
Entra administrator to enrol each workload's managed identity as a database role
and pre-create the extensions the storage adapters require. The cloud endpoint is
Entra-only and password-disabled, so the workloads authenticate as themselves and
self-bootstrap their own (owned) schemas at startup; this bootstrap supplies only
the admin-level prerequisites those self-bootstraps depend on.

These checks need no live server: the pure statement builders are asserted
directly, and the orchestration is driven against a recording fake connection so
the idempotency (re-run) behaviour and the least-privilege grant are provable
without Postgres. The driver and Entra imports are deferred in the module under
test, so importing it -- and these unit checks -- pull in neither psycopg nor
azure (the final test proves it in a clean subprocess).
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Final

import pytest

from sage.storage.postgres import cloud_bootstrap as cb

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]

_SAGE_ROLE: Final[str] = "id-sage-prod"
_BFF_ROLE: Final[str] = "id-cas-bff-prod"


# ---------------------------------------------------------------------------
# Recording fake connection + factory
#
# Mimics the slice of the psycopg async connection the bootstrap uses:
# ``await conn.execute(sql, params)`` returning a cursor with an async
# ``fetchone``. The pg_roles existence probe resolves against a configurable
# set of already-present roles, so both the create path and the converged
# re-run path are reachable without a server.
#
# The bootstrap opens *two* connections via a ``connect(database)`` factory: one
# to the ``postgres`` maintenance database for principal creation and grants, one
# to the application database for extensions. ``_RecordingFactory`` is that
# factory; it records every connection it opens and the database it targeted, so
# a test can recover the connection made to a given database and assert which
# statements ran on it.
# ---------------------------------------------------------------------------


class _RecordingCursor:
    def __init__(self, row: tuple | None) -> None:
        self._row = row

    async def fetchone(self) -> tuple | None:
        return self._row


class _RecordingConn:
    def __init__(
        self,
        database: str,
        existing_roles: tuple[str, ...] = (),
        withheld_extensions: tuple[str, ...] = (),
        installed_version: str | None = "0.8.7",
        library_version: str | None = "0.8.7",
        version_read_error: Exception | None = None,
        update_error: Exception | None = None,
    ) -> None:
        self.database = database
        # ``ALTER EXTENSION vector UPDATE`` moves the installed version to the
        # library's, as Postgres does; ``update_error`` makes it raise instead.
        self.update_error = update_error
        self.existing = set(existing_roles)
        # The installed (``pg_extension.extversion``) and library
        # (``pg_available_extensions.default_version``) ``vector`` versions the
        # version report reads; ``version_read_error`` makes either read raise.
        self.installed_version = installed_version
        self.library_version = library_version
        self.version_read_error = version_read_error
        # Extensions to report *absent* from ``pg_extension`` even after a
        # ``CREATE EXTENSION`` ran for them -- the injected "the create
        # succeeded but did not land in this database" case the bootstrap's
        # post-create verification must catch.
        self.withheld = set(withheld_extensions)
        self.created_extensions: set[str] = set()
        self.calls: list[tuple[str, tuple | None]] = []

    async def execute(self, sql: str, params: tuple | None = None) -> _RecordingCursor:
        self.calls.append((sql, params))
        if sql.startswith("ALTER EXTENSION"):
            if self.update_error is not None:
                raise self.update_error
            self.installed_version = self.library_version
            return _RecordingCursor(None)
        if "extversion" in sql or "pg_available_extensions" in sql:
            if self.version_read_error is not None:
                raise self.version_read_error
            value = self.installed_version if "extversion" in sql else self.library_version
            return _RecordingCursor(None if value is None else (value,))
        if "pg_roles" in sql:
            role = params[0] if params else None
            return _RecordingCursor((1,) if role in self.existing else None)
        if "CREATE EXTENSION" in sql and '"' in sql:
            # Record the extension a CREATE ran for so the presence probe can
            # report it present -- mirroring the live no-op-once-present semantics.
            self.created_extensions.add(sql.split('"')[1])
            return _RecordingCursor(None)
        if "pg_extension" in sql:
            ext = params[0] if params else None
            present = ext in self.created_extensions and ext not in self.withheld
            return _RecordingCursor((1,) if present else None)
        return _RecordingCursor(None)

    @property
    def sql(self) -> list[str]:
        return [s for s, _ in self.calls]


class _RecordingFactory:
    """A ``connect(database)`` factory recording every connection it opens.

    Each call yields a fresh :class:`_RecordingConn` bound to ``database`` and
    appends it to :attr:`opened`, so a test can recover the connection made to a
    given database and assert the statements that ran on it.
    """

    def __init__(
        self,
        existing_roles: tuple[str, ...] = (),
        withheld_extensions: tuple[str, ...] = (),
        **version_kwargs: object,
    ) -> None:
        self._existing = existing_roles
        self._withheld = withheld_extensions
        self._version_kwargs = version_kwargs
        self.opened: list[_RecordingConn] = []

    def __call__(self, database: str) -> contextlib.AbstractAsyncContextManager[_RecordingConn]:
        conn = _RecordingConn(database, self._existing, self._withheld, **self._version_kwargs)
        self.opened.append(conn)
        return self._cm(conn)

    @contextlib.asynccontextmanager
    async def _cm(self, conn: _RecordingConn) -> AsyncIterator[_RecordingConn]:
        yield conn

    def conn_for(self, database: str) -> _RecordingConn:
        """The single connection opened against ``database`` (asserts exactly one)."""
        matches = [c for c in self.opened if c.database == database]
        assert len(matches) == 1, (
            f"expected exactly one connection to {database!r}; got {len(matches)} "
            f"(opened: {[c.database for c in self.opened]})"
        )
        return matches[0]


def _create_principal_roles(conn: _RecordingConn) -> list[str]:
    """The role names a ``pgaadauth_create_principal`` call was issued for."""
    return [
        params[0] for sql, params in conn.calls if "pgaadauth_create_principal" in sql and params
    ]


# ---------------------------------------------------------------------------
# Pure statement builders
# ---------------------------------------------------------------------------


def test_extension_statements_idempotent_and_required() -> None:
    """The default extension set creates pgvector and pgstattuple, idempotently,
    with vector first (it underpins the content store's embedding column).
    """
    statements = cb.extension_statements()
    assert 'CREATE EXTENSION IF NOT EXISTS "vector"' in statements
    assert 'CREATE EXTENSION IF NOT EXISTS "pgstattuple"' in statements
    assert all("IF NOT EXISTS" in s for s in statements), "extension creates must be idempotent"
    assert "vector" in statements[0], f"vector must be created first; got {statements}"
    # The default list is the canonical schema-module list, not an ad-hoc copy.
    assert cb.DEFAULT_EXTENSIONS == ("vector", "pgstattuple")


def test_grant_statement_is_least_privilege() -> None:
    """The grant is exactly CONNECT + CREATE on the database and nothing more --
    never the broad azure_pg_admin role or SUPERUSER.
    """
    grant = cb.grant_statement("sage", _SAGE_ROLE)
    assert grant == 'GRANT CONNECT, CREATE ON DATABASE "sage" TO "id-sage-prod"'
    lowered = grant.lower()
    assert "azure_pg_admin" not in lowered
    assert "superuser" not in lowered


def test_create_principal_statement_casts_role_to_text() -> None:
    """The bound role parameter is cast to ``::text`` so Postgres resolves the
    pgaadauth_create_principal(text, boolean, boolean) overload instead of failing
    on an ``unknown``-typed parameter.
    """
    sql = cb.create_principal_statement()
    assert sql == "SELECT pgaadauth_create_principal(%s::text, false, false)"
    assert "%s::text" in sql


def test_validate_role_name_accepts_mi_names() -> None:
    """Managed-identity role names validate; injection payloads and malformed
    names are rejected before any name reaches an interpolated GRANT.
    """
    assert cb.validate_role_name(_SAGE_ROLE) == _SAGE_ROLE
    assert cb.validate_role_name(_BFF_ROLE) == _BFF_ROLE
    for bad in ("bad name", 'r"; DROP ROLE x; --', "", "role;", "Role-Upper", "id_sage"):
        with pytest.raises(ValueError):
            cb.validate_role_name(bad)


def test_pgstattuple_grant_statement_is_execute_only_least_privilege() -> None:
    """The grant is exactly EXECUTE on the pgstattuple bloat-measurement functions and
    nothing more -- never a broad object grant, the admin role, or superuser. Both the
    ``text`` and ``regclass`` overloads are named, so it covers however the unknown-typed
    ``'chunks'`` literal in the content-store queries resolves.
    """
    grant = cb.pgstattuple_grant_statement(_SAGE_ROLE)
    assert grant == (
        'GRANT EXECUTE ON FUNCTION pgstattuple(text), pgstattuple(regclass) TO "id-sage-prod"'
    )
    assert "pgstattuple(text)" in grant and "pgstattuple(regclass)" in grant
    lowered = grant.lower()
    assert "execute" in lowered
    assert "grant all" not in lowered
    assert "azure_pg_admin" not in lowered
    assert "superuser" not in lowered


def test_pgstattuple_grant_statement_validates_role_name() -> None:
    """The role is interpolated as a quoted identifier (it cannot be a bind parameter),
    so a malformed or injection name is rejected before it reaches the GRANT -- the same
    discipline ``grant_statement`` applies.
    """
    assert cb.pgstattuple_grant_statement(_SAGE_ROLE) == (
        'GRANT EXECUTE ON FUNCTION pgstattuple(text), pgstattuple(regclass) TO "id-sage-prod"'
    )
    assert cb.pgstattuple_grant_statement(_BFF_ROLE).endswith('TO "id-cas-bff-prod"')
    for bad in ("bad name", 'r"; DROP ROLE x; --', "", "role;", "Role-Upper", "id_sage"):
        with pytest.raises(ValueError):
            cb.pgstattuple_grant_statement(bad)


# ---------------------------------------------------------------------------
# Orchestration against the recording fake factory
#
# The bootstrap opens two connections via the factory: principal creation and
# the database-scoped grant run on the connection to the ``postgres``
# maintenance database (where the ``pgaadauth_*`` functions live); extension
# creation runs on the connection to the application database (extensions are
# per-database). These checks assert that routing, the idempotent re-run, and
# the least-privilege posture.
# ---------------------------------------------------------------------------


async def test_bootstrap_creates_absent_principals() -> None:
    """When neither role exists yet, the bootstrap enrols each managed identity as
    a database role on the maintenance connection and pre-creates the extensions on
    the application connection.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])

    created = _create_principal_roles(factory.conn_for("postgres"))
    assert created == [_SAGE_ROLE, _BFF_ROLE], f"both roles must be created; got {created}"
    app_sql = factory.conn_for("sage").sql
    assert any('CREATE EXTENSION IF NOT EXISTS "vector"' in s for s in app_sql)
    assert any('CREATE EXTENSION IF NOT EXISTS "pgstattuple"' in s for s in app_sql)


async def test_bootstrap_create_principal_casts_param_to_text() -> None:
    """The create-principal statement the bootstrap issues binds the role with an
    explicit ``::text`` cast -- proving ``ensure_principal`` uses the cast builder,
    not just that the builder is correct in isolation.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE])
    create_sql = [s for s in factory.conn_for("postgres").sql if "pgaadauth_create_principal" in s]
    assert create_sql, "a create-principal statement must be issued"
    assert all("%s::text" in s for s in create_sql), (
        f"the create-principal call must cast the role param to ::text; got {create_sql}"
    )


async def test_bootstrap_idempotent_when_principals_exist() -> None:
    """Re-running converges: when both roles already exist, no create-principal is
    issued (which would error on the live server), yet the grants and extension
    creates -- all IF-NOT-EXISTS / re-grantable -- still run, and nothing raises.
    """
    factory = _RecordingFactory(existing_roles=(_SAGE_ROLE, _BFF_ROLE))
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])

    admin = factory.conn_for("postgres")
    assert _create_principal_roles(admin) == [], (
        "no principal must be re-created on a converged run"
    )
    grants = [s for s in admin.sql if s.startswith("GRANT")]
    assert len(grants) == 2, f"both grants must still run on re-run; got {grants}"
    assert any('CREATE EXTENSION IF NOT EXISTS "vector"' in s for s in factory.conn_for("sage").sql)


async def test_bootstrap_grants_create_on_database_each_role() -> None:
    """Each role receives CONNECT + CREATE on the database -- the privilege its
    self-bootstrap needs to create and own its schema(s) -- on the maintenance
    connection.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    admin_sql = factory.conn_for("postgres").sql
    for role in (_SAGE_ROLE, _BFF_ROLE):
        assert any(
            s == f'GRANT CONNECT, CREATE ON DATABASE "sage" TO "{role}"' for s in admin_sql
        ), f"missing CONNECT, CREATE ON DATABASE grant for {role}"


async def test_bootstrap_never_grants_admin_role() -> None:
    """No statement the bootstrap emits -- on either connection, first run or
    re-run -- grants the broad admin role or superuser.
    """
    for existing in ((), (_SAGE_ROLE, _BFF_ROLE)):
        factory = _RecordingFactory(existing_roles=existing)
        await cb.bootstrap_cloud_postgres(
            factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE]
        )
        for conn in factory.opened:
            for sql in conn.sql:
                lowered = sql.lower()
                assert "azure_pg_admin" not in lowered, f"admin-role grant leaked: {sql}"
                assert "superuser" not in lowered, f"superuser grant leaked: {sql}"


# ---------------------------------------------------------------------------
# Connection routing -- the fix: principal/grant work and extension work land on
# the right database's connection.
# ---------------------------------------------------------------------------


async def test_principals_and_grants_route_to_maintenance_database() -> None:
    """Principal creation and the database-scoped grant issue against the
    ``postgres`` maintenance database -- where the ``pgaadauth_*`` functions live --
    and no extension statement leaks onto that connection.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    admin = factory.conn_for(cb.MAINTENANCE_DATABASE)
    assert _create_principal_roles(admin) == [_SAGE_ROLE, _BFF_ROLE]
    assert [s for s in admin.sql if s.startswith("GRANT")] == [
        f'GRANT CONNECT, CREATE ON DATABASE "sage" TO "{_SAGE_ROLE}"',
        f'GRANT CONNECT, CREATE ON DATABASE "sage" TO "{_BFF_ROLE}"',
    ]
    assert not any("CREATE EXTENSION" in s for s in admin.sql), (
        f"no extension may run on the maintenance connection; got {admin.sql}"
    )


async def test_extensions_route_to_application_database() -> None:
    """Extension creation issues against the application database (extensions are
    per-database), and no principal creation or database-scoped grant leaks onto that
    connection. The only grants it carries are the per-role pgstattuple EXECUTE grants --
    function grants are per-database, so they belong here, not on the maintenance
    connection.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    app = factory.conn_for("sage")
    assert any('CREATE EXTENSION IF NOT EXISTS "vector"' in s for s in app.sql)
    assert any('CREATE EXTENSION IF NOT EXISTS "pgstattuple"' in s for s in app.sql)
    assert not any("pgaadauth_create_principal" in s for s in app.sql), (
        f"no principal creation may run on the application connection; got {app.sql}"
    )
    assert not any("ON DATABASE" in s for s in app.sql), (
        f"the database-scoped CONNECT/CREATE grant must stay on the maintenance "
        f"connection, not the application one; got {app.sql}"
    )
    # The grants that do run here are exactly the per-role pgstattuple EXECUTE grants.
    app_grants = [s for s in app.sql if s.startswith("GRANT")]
    assert app_grants and all("EXECUTE ON FUNCTION pgstattuple" in s for s in app_grants), (
        f"the only grants on the application connection must be pgstattuple EXECUTE "
        f"grants; got {app_grants}"
    )


async def test_bootstrap_grants_pgstattuple_execute_to_each_role_on_app_connection() -> None:
    """Each workload role receives EXECUTE on the pgstattuple functions -- the privilege
    ``vault_stats`` needs to read chunks-table bloat -- issued on the *application*
    connection (function grants are per-database), never on the maintenance connection.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    app_sql = factory.conn_for("sage").sql
    for role in (_SAGE_ROLE, _BFF_ROLE):
        assert any(s == cb.pgstattuple_grant_statement(role) for s in app_sql), (
            f"missing pgstattuple EXECUTE grant for {role} on the application connection"
        )
    maint_sql = factory.conn_for("postgres").sql
    assert not any("pgstattuple" in s and s.startswith("GRANT") for s in maint_sql), (
        f"the pgstattuple grant must not run on the maintenance connection; got {maint_sql}"
    )


async def test_bootstrap_pgstattuple_grant_runs_after_extension_creation() -> None:
    """The pgstattuple EXECUTE grant is issued only after the extension is created on the
    application connection -- granting execute on a function that does not yet exist would
    error on the live server.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE])
    app_sql = factory.conn_for("sage").sql
    create_idx = next(
        i for i, s in enumerate(app_sql) if 'CREATE EXTENSION IF NOT EXISTS "pgstattuple"' in s
    )
    grant_idx = next(i for i, s in enumerate(app_sql) if "EXECUTE ON FUNCTION pgstattuple" in s)
    assert create_idx < grant_idx, (
        f"pgstattuple must be created before it is granted; got order {app_sql}"
    )


async def test_bootstrap_pgstattuple_grant_skipped_when_extension_absent() -> None:
    """When the resolved extension set omits pgstattuple (a ``PG_EXTENSIONS`` override
    could), no pgstattuple statement is emitted on any connection -- the bootstrap never
    grants execute on a function it did not provision.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(
        factory, database="sage", app_roles=[_SAGE_ROLE], extensions=["vector"]
    )
    for conn in factory.opened:
        assert not any("pgstattuple" in s for s in conn.sql), (
            f"no pgstattuple statement may run when the extension is not in the set; "
            f"got {conn.sql} on {conn.database!r}"
        )


async def test_bootstrap_opens_two_connections_one_per_database() -> None:
    """The bootstrap opens exactly two connections -- one to the maintenance
    database and one to the application database -- never collapsing back to a
    single connection (the defect this fix corrects).
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE])
    assert sorted(c.database for c in factory.opened) == ["postgres", "sage"]


# ---------------------------------------------------------------------------
# Extension self-verification -- the pre-created set must actually land in the
# application database (the one the workload connects to). A create that does not
# land would otherwise surface only later, as an InsufficientPrivilege when the
# unprivileged workload retries CREATE EXTENSION; this check fails the bootstrap
# loud instead.
# ---------------------------------------------------------------------------


async def test_bootstrap_verifies_extensions_on_application_connection() -> None:
    """After creating the extensions, the bootstrap probes ``pg_extension`` on the
    *application* connection for each one -- proving they actually landed in the
    database the workload connects to, not merely that a CREATE was issued.
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    app = factory.conn_for("sage")
    probed = [params[0] for sql, params in app.calls if "pg_extension" in sql and params]
    assert "vector" in probed and "pgstattuple" in probed, (
        f"both extensions must be verified present on the app connection; probed {probed}"
    )


async def test_extension_verification_does_not_touch_maintenance_connection() -> None:
    """The presence check runs only on the application connection -- the database
    the workload connects to. It must never probe the maintenance connection, whose
    extension state is irrelevant to the workload (and where the workload never runs).
    """
    factory = _RecordingFactory(existing_roles=())
    await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE])
    assert not any("pg_extension" in s for s in factory.conn_for("postgres").sql), (
        "the extension presence check must not run on the maintenance connection"
    )


async def test_bootstrap_fails_loud_when_extension_absent_in_app_database() -> None:
    """If an extension create does not land in the application database -- the exact
    scoping/effectiveness failure that left the workload's CREATE EXTENSION facing an
    absent ``vector`` (InsufficientPrivilege) -- the bootstrap raises, naming the
    database and the missing extension, instead of completing silently.
    """
    factory = _RecordingFactory(existing_roles=(), withheld_extensions=("vector",))
    with pytest.raises(RuntimeError, match=r"vector") as excinfo:
        await cb.bootstrap_cloud_postgres(
            factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE]
        )
    message = str(excinfo.value)
    assert "vector" in message and "sage" in message, (
        f"the error must name the absent extension and the database; got {message!r}"
    )


def test_maintenance_database_is_builtin_postgres() -> None:
    """The maintenance database the principal work targets is the fixed Azure
    Flexible Server built-in ``postgres`` -- not the application database.
    """
    assert cb.MAINTENANCE_DATABASE == "postgres"


# ---------------------------------------------------------------------------
# Environment parsing
# ---------------------------------------------------------------------------


def test_config_from_env_reads_job_env() -> None:
    """The job config is read entirely from the environment the Bicep job injects;
    a missing required coordinate fails loud rather than connecting to nothing.
    """
    env = {
        "PG_FQDN": "psql.example.private.postgres.database.azure.com",
        "PG_DATABASE": "sage",
        "PG_ADMIN_USER": "id-pg-bootstrap-prod",
        "SAGE_DB_ROLE": _SAGE_ROLE,
        "BFF_DB_ROLE": _BFF_ROLE,
    }
    cfg = cb._config_from_env(env)
    assert cfg.host == env["PG_FQDN"]
    assert cfg.database == "sage"
    assert cfg.admin_user == "id-pg-bootstrap-prod"
    assert cfg.app_roles == (_SAGE_ROLE, _BFF_ROLE)
    assert cfg.extensions == cb.DEFAULT_EXTENSIONS

    # An explicit override list is honoured.
    cfg2 = cb._config_from_env({**env, "PG_EXTENSIONS": "vector, pgstattuple"})
    assert cfg2.extensions == ("vector", "pgstattuple")

    for missing in ("PG_FQDN", "PG_DATABASE", "PG_ADMIN_USER", "SAGE_DB_ROLE", "BFF_DB_ROLE"):
        broken = {k: v for k, v in env.items() if k != missing}
        with pytest.raises(ValueError):
            cb._config_from_env(broken)


# ---------------------------------------------------------------------------
# _run shutdown hygiene: the short-lived job closes the cached Entra credential
# ---------------------------------------------------------------------------


def _bootstrap_env() -> dict[str, str]:
    return {
        "PG_FQDN": "psql.example.private.postgres.database.azure.com",
        "PG_DATABASE": "sage",
        "PG_ADMIN_USER": "id-pg-bootstrap-prod",
        "SAGE_DB_ROLE": _SAGE_ROLE,
        "BFF_DB_ROLE": _BFF_ROLE,
    }


def _patch_run_deferred(monkeypatch) -> dict[str, int]:
    """Patch _run's deferred credential collaborators; return the close-call counter."""
    import sage.storage.postgres.managed_identity as mi

    monkeypatch.setattr(mi, "get_postgres_credential", lambda: object())
    monkeypatch.setattr(mi, "make_token_auth_connection_class", lambda cred: object())
    closed = {"n": 0}

    async def _fake_close():
        closed["n"] += 1

    monkeypatch.setattr(mi, "close_postgres_credential", _fake_close)
    return closed


async def test_run_closes_credential_at_shutdown(monkeypatch):
    """``_run`` closes the cached aio Entra credential at shutdown so the short-lived
    bootstrap job does not leak its aiohttp session on exit.

    Anti-coincidental-pass: the counter increments only if ``_run`` awaits
    ``close_postgres_credential`` -- a run without the cleanup ``finally`` leaves it
    at zero.
    """
    closed = _patch_run_deferred(monkeypatch)

    async def _ok_bootstrap(connect, **kwargs):
        return None

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _ok_bootstrap)

    await cb._run(env=_bootstrap_env())

    assert closed["n"] == 1


async def test_run_closes_credential_even_when_bootstrap_raises(monkeypatch):
    """Cleanup is ``finally``-guaranteed: a bootstrap failure still closes the
    credential before the error propagates."""
    closed = _patch_run_deferred(monkeypatch)

    async def _boom_bootstrap(connect, **kwargs):
        raise RuntimeError("bootstrap blew up")

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _boom_bootstrap)

    with pytest.raises(RuntimeError, match="bootstrap blew up"):
        await cb._run(env=_bootstrap_env())

    assert closed["n"] == 1


# ---------------------------------------------------------------------------
# pgvector version report (read-only, never fails the bootstrap)
# ---------------------------------------------------------------------------

_REPORT_PREFIX: Final[str] = "pgvector version report:"


@pytest.mark.parametrize(
    ("installed", "library", "declared", "status"),
    [
        ("0.8.7", "0.8.7", "0.8.7", "current"),
        ("0.8.10", "0.8.10", "0.8.7", "current"),
        ("0.8.2", "0.8.7", "0.8.7", "installed-behind"),
        ("0.8.0", "0.8.0", "0.8.7", "library-behind"),
        ("0.8.0", "0.8.2", "0.8.7", "library-behind"),
        ("0.8.0", "0.8.0", None, "declared-unknown"),
        ("0.8.0", "0.8.0", "", "declared-unknown"),
        ("0.8.x", "0.8.7", "0.8.7", "unknown"),
        ("0.8.7", "0.8.7", "latest", "unknown"),
        (None, "0.8.7", "0.8.7", "unknown"),
    ],
)
def test_report_line_names_every_version_and_the_status(installed, library, declared, status):
    """One line names the database, the installed, library and declared versions,
    and the comparison. Versions compare numerically (0.8.10 is after 0.8.7), a
    library older than the declaration is reported as such -- an extension update
    cannot fix it -- and an unparseable or absent version never raises.
    """
    line = cb.pgvector_report_line("sage", installed, library, declared)
    assert line.startswith(_REPORT_PREFIX)
    assert "\n" not in line
    assert "database='sage'" in line
    assert f"installed={installed or 'absent'}" in line
    assert f"library={library}" in line
    assert f"declared={declared or 'absent'}" in line
    assert line.split("status=", 1)[1].split()[0] == status


@pytest.mark.parametrize(
    ("installed", "library", "declared", "status"),
    [
        ("0.8.2", "0.8.7", "0.8.7", "installed-behind"),
        ("0.7.4", "0.8.0", "0.8.7", "library-behind"),
        ("0.8.0", "0.8.7", None, "declared-unknown"),
    ],
)
def test_update_hint_appears_whenever_the_installed_version_trails_the_library(
    installed, library, declared, status
):
    """The manual ``ALTER EXTENSION vector UPDATE`` hint appears exactly when an
    update would move the database: the installed version is behind the server's
    library, whatever the status relative to the declaration.
    """
    line = cb.pgvector_report_line("sage", installed, library, declared)
    assert f"status={status}" in line
    assert "ALTER EXTENSION vector UPDATE" in line


@pytest.mark.parametrize(
    ("installed", "library", "declared"),
    [("0.8.7", "0.8.7", "0.8.7"), ("0.8.0", "0.8.0", "0.8.7"), (None, "0.8.7", "0.8.7")],
)
def test_no_update_hint_when_the_database_matches_its_library(installed, library, declared):
    assert "ALTER EXTENSION" not in cb.pgvector_report_line("sage", installed, library, declared)


@pytest.mark.parametrize("library", [None, "0.8.x", "\u00b2.8.7"])
def test_absent_or_odd_library_is_unknown_not_an_error(library):
    line = cb.pgvector_report_line("sage", "0.8.7", library, "0.8.7")
    assert f"library={library or 'absent'}" in line
    assert "status=unknown" in line


async def test_report_renders_absent_catalog_rows():
    conn = _RecordingConn("sage", installed_version=None, library_version=None)
    line = await cb.report_pgvector_version(conn, "sage", "0.8.7")
    assert "installed=absent" in line and "library=absent" in line
    assert "status=unknown" in line


async def test_report_never_raises_on_an_unexpected_catalog_value():
    conn = _RecordingConn("sage", installed_version=8, library_version="0.8.7")  # type: ignore[arg-type]
    line = await cb.report_pgvector_version(conn, "sage", "0.8.7")
    assert line.startswith(_REPORT_PREFIX)
    assert "status=" in line


async def test_bootstrap_reports_an_absent_declared_release():
    """Without a declared release the entry point still returns the report."""
    factory = _RecordingFactory(installed_version="0.8.0", library_version="0.8.0")
    line = await cb.bootstrap_cloud_postgres(factory, database="sage", app_roles=(_SAGE_ROLE,))
    assert line.startswith(_REPORT_PREFIX)
    assert "declared=absent" in line and "status=declared-unknown" in line


def test_unreadable_line_names_the_error_class_not_its_message():
    line = cb.pgvector_unreadable_line("sage", PermissionError("secret detail"))
    assert line.startswith(_REPORT_PREFIX)
    assert "database='sage'" in line
    assert "status=unreadable" in line
    assert "PermissionError" in line
    assert "secret detail" not in line


async def test_report_reads_only_and_compares_with_the_declared_release():
    conn = _RecordingConn("sage", installed_version="0.8.2", library_version="0.8.7")
    line = await cb.report_pgvector_version(conn, "sage", "0.8.7")
    assert "status=installed-behind" in line
    assert conn.calls, "the report must read the catalog"
    for sql, _ in conn.calls:
        assert sql.lstrip().upper().startswith("SELECT"), sql
        assert "ALTER" not in sql.upper(), sql
    assert any("extversion" in sql for sql in conn.sql)
    assert any("pg_available_extensions" in sql for sql in conn.sql)


async def test_report_failure_is_reported_not_raised():
    conn = _RecordingConn("sage", version_read_error=RuntimeError("permission denied"))
    line = await cb.report_pgvector_version(conn, "sage", "0.8.7")
    assert "status=unreadable" in line
    assert "RuntimeError" in line


async def test_bootstrap_returns_the_report_from_the_application_database():
    """The report runs on the application connection, after the extensions are
    created and verified, and is returned to the caller; the maintenance
    connection never reads the extension version.
    """
    factory = _RecordingFactory(installed_version="0.8.0", library_version="0.8.0")
    line = await cb.bootstrap_cloud_postgres(
        factory, database="sage", app_roles=(_SAGE_ROLE,), declared_pgvector="0.8.7"
    )
    assert line.startswith(_REPORT_PREFIX)
    assert "status=library-behind" in line
    app_sql = factory.conn_for("sage").sql
    first_report = next(i for i, s in enumerate(app_sql) if "extversion" in s)
    last_verify = max(
        i
        for i, s in enumerate(app_sql)
        if "FROM pg_extension WHERE extname" in s and "extversion" not in s
    )
    assert first_report > last_verify
    assert not any("extversion" in s for s in factory.conn_for(cb.MAINTENANCE_DATABASE).sql)
    assert not any("ALTER EXTENSION" in s for c in factory.opened for s in c.sql)


async def test_bootstrap_completes_when_the_version_read_fails():
    factory = _RecordingFactory(version_read_error=RuntimeError("boom"))
    line = await cb.bootstrap_cloud_postgres(
        factory, database="sage", app_roles=(_SAGE_ROLE,), declared_pgvector="0.8.7"
    )
    assert "status=unreadable" in line
    # The grants after extension creation still ran.
    assert any("pgstattuple" in s and "GRANT EXECUTE" in s for s in factory.conn_for("sage").sql)


def test_config_reads_the_optional_declared_release():
    env = _bootstrap_env()
    assert cb._config_from_env(env).declared_pgvector is None
    assert cb._config_from_env({**env, "PGVECTOR_DECLARED_RELEASE": ""}).declared_pgvector is None
    assert (
        cb._config_from_env({**env, "PGVECTOR_DECLARED_RELEASE": "0.8.7"}).declared_pgvector
        == "0.8.7"
    )


async def test_run_prints_the_report_line(monkeypatch, capsys):
    _patch_run_deferred(monkeypatch)
    seen: dict[str, object] = {}

    async def _reporting_bootstrap(connect, **kwargs):
        seen.update(kwargs)
        return f"{_REPORT_PREFIX} database='sage' status=current"

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _reporting_bootstrap)
    await cb._run(env={**_bootstrap_env(), "PGVECTOR_DECLARED_RELEASE": "0.8.7"})
    assert seen["declared_pgvector"] == "0.8.7"
    out = capsys.readouterr().out.splitlines()
    assert f"{_REPORT_PREFIX} database='sage' status=current" in out


# ---------------------------------------------------------------------------
# Opt-in pgvector extension update
# ---------------------------------------------------------------------------

_UPDATE_SQL: Final[str] = "ALTER EXTENSION vector UPDATE"


def _update_calls(conn: _RecordingConn) -> list[str]:
    return [s for s in conn.sql if s.startswith("ALTER EXTENSION")]


async def test_update_is_off_by_default():
    """Without the switch the bootstrap issues no ``ALTER EXTENSION`` on either
    connection and returns the same report line as the report alone would.
    """
    factory = _RecordingFactory(installed_version="0.8.2", library_version="0.8.7")
    line = await cb.bootstrap_cloud_postgres(
        factory, database="sage", app_roles=(_SAGE_ROLE, _BFF_ROLE), declared_pgvector="0.8.7"
    )
    assert not any(_update_calls(c) for c in factory.opened)
    assert line == cb.pgvector_report_line("sage", "0.8.2", "0.8.7", "0.8.7")


async def test_update_false_issues_no_alter():
    factory = _RecordingFactory(installed_version="0.8.2", library_version="0.8.7")
    line = await cb.bootstrap_cloud_postgres(
        factory,
        database="sage",
        app_roles=(_SAGE_ROLE,),
        declared_pgvector="0.8.7",
        update_pgvector=False,
    )
    assert not any(_update_calls(c) for c in factory.opened)
    assert "status=installed-behind" in line


async def test_update_on_and_behind_runs_once_in_the_application_database():
    """With the switch on, a database behind its library is updated exactly once,
    on the application connection, after the extensions are verified and before
    the pgstattuple grants and the version report, which then reads the updated
    state.
    """
    factory = _RecordingFactory(installed_version="0.8.2", library_version="0.8.7")
    line = await cb.bootstrap_cloud_postgres(
        factory,
        database="sage",
        app_roles=(_SAGE_ROLE, _BFF_ROLE),
        declared_pgvector="0.8.7",
        update_pgvector=True,
    )
    app_sql = factory.conn_for("sage").sql
    assert _update_calls(factory.conn_for("sage")) == [_UPDATE_SQL]
    assert not _update_calls(factory.conn_for(cb.MAINTENANCE_DATABASE))
    update_at = app_sql.index(_UPDATE_SQL)
    last_verify = max(
        i
        for i, s in enumerate(app_sql)
        if "FROM pg_extension WHERE extname" in s and "extversion" not in s
    )
    first_grant = next(i for i, s in enumerate(app_sql) if "GRANT EXECUTE" in s)
    first_report = next(i for i, s in enumerate(app_sql) if "extversion" in s)
    assert last_verify < update_at < first_grant < first_report
    assert "installed=0.8.7" in line
    assert "status=current" in line
    assert "ALTER EXTENSION" not in line


async def test_update_on_with_a_short_library_reports_library_behind():
    factory = _RecordingFactory(installed_version="0.8.0", library_version="0.8.2")
    line = await cb.bootstrap_cloud_postgres(
        factory,
        database="sage",
        app_roles=(_SAGE_ROLE,),
        declared_pgvector="0.8.7",
        update_pgvector=True,
    )
    assert _update_calls(factory.conn_for("sage")) == [_UPDATE_SQL]
    assert "installed=0.8.2" in line
    assert "status=library-behind" in line
    assert "ALTER EXTENSION" not in line


async def test_update_on_and_current_is_a_safe_repeatable_no_op():
    """An already-current extension takes the update as a no-op, and a second run
    behaves the same.
    """
    for _ in range(2):
        factory = _RecordingFactory(installed_version="0.8.7", library_version="0.8.7")
        line = await cb.bootstrap_cloud_postgres(
            factory,
            database="sage",
            app_roles=(_SAGE_ROLE,),
            declared_pgvector="0.8.7",
            update_pgvector=True,
        )
        assert _update_calls(factory.conn_for("sage")) == [_UPDATE_SQL]
        assert "installed=0.8.7" in line and "status=current" in line


async def test_update_failure_fails_the_bootstrap_before_grants_and_report():
    """A failed update propagates the Postgres error: no pgstattuple grant runs and
    no version report is read, so nothing proceeds as if the update had landed.
    """
    error = RuntimeError('extension "vector" has no update path')
    factory = _RecordingFactory(
        installed_version="0.8.2", library_version="0.8.7", update_error=error
    )
    with pytest.raises(RuntimeError) as raised:
        await cb.bootstrap_cloud_postgres(
            factory,
            database="sage",
            app_roles=(_SAGE_ROLE,),
            declared_pgvector="0.8.7",
            update_pgvector=True,
        )
    assert raised.value is error
    app_sql = factory.conn_for("sage").sql
    assert not any("GRANT EXECUTE" in s for s in app_sql)
    assert not any("extversion" in s or "pg_available_extensions" in s for s in app_sql)


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, False), ("", False), ("false", False), ("true", True)]
)
def test_config_reads_the_update_switch(raw, expected):
    env = _bootstrap_env()
    if raw is not None:
        env[cb.PGVECTOR_UPDATE_ENV] = raw
    assert cb._config_from_env(env).update_pgvector is expected


@pytest.mark.parametrize("raw", ["TRUE", "True", "1", "yes", "on", " true", "false "])
def test_config_refuses_an_unrecognised_update_switch(raw):
    env = {**_bootstrap_env(), cb.PGVECTOR_UPDATE_ENV: raw}
    with pytest.raises(ValueError, match=cb.PGVECTOR_UPDATE_ENV):
        cb._config_from_env(env)


def test_update_switch_variable_name():
    assert cb.PGVECTOR_UPDATE_ENV == "PGVECTOR_UPDATE"


@pytest.mark.parametrize("switch", ["true", "false", None])
async def test_run_passes_the_switch_and_announces_only_an_applied_update(
    monkeypatch, capsys, switch
):
    _patch_run_deferred(monkeypatch)
    seen: dict[str, object] = {}

    async def _bootstrap(connect, **kwargs):
        seen.update(kwargs)
        return f"{_REPORT_PREFIX} database='sage' status=current"

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _bootstrap)
    env = _bootstrap_env()
    if switch is not None:
        env[cb.PGVECTOR_UPDATE_ENV] = switch
    await cb._run(env=env)
    assert seen["update_pgvector"] is (switch == "true")
    out = capsys.readouterr().out.splitlines()
    announced = [line for line in out if line.startswith("pgvector extension update:")]
    if switch == "true":
        assert announced == ["pgvector extension update: applied in database 'sage'"]
        assert out.index(announced[0]) < out.index(
            f"{_REPORT_PREFIX} database='sage' status=current"
        )
    else:
        assert announced == []


async def test_run_prints_nothing_when_the_update_fails(monkeypatch, capsys):
    _patch_run_deferred(monkeypatch)

    async def _failing(connect, **kwargs):
        raise RuntimeError("update failed")

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _failing)
    with pytest.raises(RuntimeError, match="update failed"):
        await cb._run(env={**_bootstrap_env(), cb.PGVECTOR_UPDATE_ENV: "true"})
    assert capsys.readouterr().out == ""


def test_update_statement_is_the_extension_update():
    assert cb.PGVECTOR_UPDATE_SQL == _UPDATE_SQL


async def test_update_statement_is_a_no_op_on_a_current_extension(pg_dsn):
    """Against a real server, the update statement is accepted and leaves an
    extension already at the library's version where it is, so a re-run is safe.
    The first update brings an extension that a template database left behind up
    to the library, so the later ones start from a known-current state. Runs in
    this process's throwaway database, never the working one.
    """
    import psycopg

    async with await psycopg.AsyncConnection.connect(pg_dsn, autocommit=True) as conn:
        await conn.execute('CREATE EXTENSION IF NOT EXISTS "vector"')
        await conn.execute(cb.PGVECTOR_UPDATE_SQL)
        read = "SELECT extversion FROM pg_extension WHERE extname = 'vector'"
        before = await (await conn.execute(read)).fetchone()
        library = await (
            await conn.execute(
                "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
            )
        ).fetchone()
        for _ in range(2):
            await conn.execute(cb.PGVECTOR_UPDATE_SQL)
        after = await (await conn.execute(read)).fetchone()
    assert before == after == library


# ---------------------------------------------------------------------------
# Lazy-import boundary (anti-coincidental for the deployment-profile guardrails)
# ---------------------------------------------------------------------------


def test_pure_helpers_need_no_driver() -> None:
    """Importing the bootstrap module pulls in neither psycopg nor azure: the
    driver and Entra imports are deferred to ``_run``/``main``, so the module is
    importable (and its pure builders usable) in any profile. A regression that
    hoists those imports to module scope fails this in a clean subprocess.
    """
    code = (
        "import sys\n"
        "import sage.storage.postgres.cloud_bootstrap as cb\n"
        "azure = sorted(m for m in sys.modules if m == 'azure' or m.startswith('azure.'))\n"
        "assert not azure, azure\n"
        "assert 'psycopg' not in sys.modules, 'psycopg imported at module scope'\n"
        "stmts = cb.extension_statements()\n"
        "assert any('vector' in s for s in stmts)\n"
        "g = cb.grant_statement('sage', 'id-sage-prod')\n"
        "assert g.startswith('GRANT CONNECT, CREATE ON DATABASE')\n"
        "cb.validate_role_name('id-cas-bff-prod')\n"
    )
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert proc.returncode == 0, f"clean-import check failed:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# Optional evaluation reader
# ---------------------------------------------------------------------------

_READER_ROLE: Final[str] = "id-reader-prod"


async def test_reader_is_enrolled_but_granted_nothing() -> None:
    """An evaluation refuses a login that can create, so CREATE must not reach it."""
    factory = _RecordingFactory()
    await cb.bootstrap_cloud_postgres(
        factory, database="sage", app_roles=[_SAGE_ROLE, _BFF_ROLE], reader_role=_READER_ROLE
    )
    assert _READER_ROLE in _create_principal_roles(factory.conn_for("postgres"))
    statements = [s for conn in factory.opened for s in conn.sql]
    assert any("GRANT" in s and _SAGE_ROLE in s for s in statements)
    assert not [s for s in statements if _READER_ROLE in s]


def test_config_reads_the_optional_reader_role() -> None:
    assert cb._config_from_env(_bootstrap_env()).reader_role is None
    assert cb._config_from_env({**_bootstrap_env(), "EVALUATION_DB_ROLE": ""}).reader_role is None
    config = cb._config_from_env({**_bootstrap_env(), "EVALUATION_DB_ROLE": _READER_ROLE})
    assert config.reader_role == _READER_ROLE
    assert _READER_ROLE not in config.app_roles


async def test_run_passes_the_reader_role(monkeypatch):
    _patch_run_deferred(monkeypatch)
    seen: dict[str, object] = {}

    async def _bootstrap(connect, **kwargs):
        seen.update(kwargs)
        return ""

    monkeypatch.setattr(cb, "bootstrap_cloud_postgres", _bootstrap)
    await cb._run(env={**_bootstrap_env(), "EVALUATION_DB_ROLE": _READER_ROLE})
    assert seen["reader_role"] == _READER_ROLE
