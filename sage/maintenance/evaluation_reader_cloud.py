"""Let one login read one vault for private evaluation, or stop it (CAS-ADR-042).

The vault's schema belongs to the SAGE identity, so only that identity can grant
access to it. The login must already exist, belong to no other role, and be unable
to change anything in the database. An evaluation checks the last of these again.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING, Final

from sage.maintenance._cloud_env import config_from_env, truthy
from sage.storage.postgres.cloud_bootstrap import validate_role_name
from sage.storage.postgres.login_rights import excess_rights
from sage.storage.postgres.schema import refuse_reserved_schema

if TYPE_CHECKING:
    from psycopg import AsyncConnection

#: The tables a private evaluation reads. No history, audit or edge table is included.
TABLES: Final[tuple[str, ...]] = (
    "vault_config",
    "documents",
    "document_tags",
    "chunks",
    "document_surface",
)

#: The checks an evaluation makes of its own login, made here before granting.
_RIGHTS: Final = excess_rights("%(login)s::name")

#: Rights those checks allow but this login must not have. Membership in any role
#: could open other vaults to it.
_REACHES_FURTHER: Final[str] = """
SELECT r.rolbypassrls OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
  FROM pg_roles r WHERE r.rolname = %(login)s
"""

_STILL_READS: Final[str] = """
SELECT has_schema_privilege(%(login)s, n.oid, 'USAGE')
   AND EXISTS (SELECT 1 FROM pg_class c
                WHERE c.relnamespace = n.oid AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
                  AND has_any_column_privilege(%(login)s, c.oid, 'SELECT'))
  FROM pg_namespace n WHERE n.nspname = %(vault)s
"""


class AccessRefused(Exception):
    """The request cannot be carried out safely. Nothing was changed."""


class AccessRemains(Exception):
    """The grants were removed, but the login can still read the vault."""


async def change_access(
    conn: AsyncConnection, *, vault_id: str, role: str, grant: bool, apply: bool
) -> str:
    """Grant or revoke ``role``'s read access to one vault, in one transaction."""
    from psycopg import sql

    refuse_reserved_schema(vault_id)
    validate_role_name(role)
    schema, login = sql.Identifier(vault_id), sql.Identifier(role)
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout = '5s'")
        found = await conn.execute(
            "SELECT to_regclass(format('%%I.vault_config', %s::text)) IS NOT NULL", (vault_id,)
        )
        if not (await found.fetchone())[0]:
            raise AccessRefused("There is no such vault.")
        names = {"login": role, "vault": vault_id}
        further = await (await conn.execute(_REACHES_FURTHER, names)).fetchone()
        if further is None:
            raise AccessRefused("There is no such login.")
        if grant:
            excess = [further, *[await (await conn.execute(q, names)).fetchone() for q in _RIGHTS]]
            if any(held for (held,) in excess):
                raise AccessRefused("The login can already do more than read.")
        if apply and grant:
            tables = sql.SQL(", ").join(sql.Identifier(vault_id, table) for table in TABLES)
            await conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, login))
            await conn.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(tables, login))
        elif apply:
            for kind in ("ALL TABLES IN SCHEMA", "SCHEMA"):
                await conn.execute(
                    sql.SQL("REVOKE ALL ON {} {} FROM {}").format(sql.SQL(kind), schema, login)
                )
    if apply and not grant:
        # Checked after the commit, so that what could be removed stays removed.
        if (await (await conn.execute(_STILL_READS, names)).fetchone())[0]:
            raise AccessRemains(
                "The grants were removed, but the login can still read this vault"
                " through another role or a grant to everyone."
            )
    action = "read access granted" if grant else "access revoked"
    return f"{'Applied' if apply else 'Preview'}: {action}; vault {vault_id!r}, login {role!r}."


async def _run_cloud(*, vault_id: str, role: str, grant: bool, apply: bool) -> int:
    from psycopg.conninfo import make_conninfo

    from sage.storage.postgres.managed_identity import (
        close_postgres_credential,
        get_postgres_credential,
        make_token_auth_connection_class,
    )
    from sage.storage.postgres.pool import PostgresConnectionParams, build_conn_kwargs

    postgres = config_from_env(os.environ).postgres
    params = PostgresConnectionParams(
        host=postgres.host, database=postgres.database, user=postgres.user, sslmode="require"
    )
    connection = make_token_auth_connection_class(get_postgres_credential())
    try:
        async with await connection.connect(
            make_conninfo(**build_conn_kwargs(params, {})), autocommit=True
        ) as conn:
            print(await change_access(conn, vault_id=vault_id, role=role, grant=grant, apply=apply))
        return 0
    except (AccessRefused, ValueError) as exc:
        print(f"refuse: {exc}", file=sys.stderr)
        return 2
    except AccessRemains as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await close_postgres_credential()


def main() -> int:
    def read(name: str) -> str:
        return os.environ.get("SAGE_EVALUATION_" + name, "").strip()

    vault_id, role = read("VAULT_ID"), read("ROLE")
    if not vault_id or not role or read("CONFIRM") != vault_id:
        print("Name the vault and the login, and retype the vault id to confirm.", file=sys.stderr)
        return 2
    return asyncio.run(
        _run_cloud(
            vault_id=vault_id,
            role=role,
            grant=os.environ.get("SAGE_MAINTENANCE_COMMAND") == "grant_evaluation_reader",
            apply=truthy(read("APPLY"), default=False),
        )
    )


if __name__ == "__main__":
    sys.exit(main())
