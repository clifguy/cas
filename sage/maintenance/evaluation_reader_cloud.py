"""Let one login read one vault for private evaluation, or stop it (CAS-ADR-042).

The vault's schema belongs to the SAGE identity, so only that identity can grant
access to it. The login must already exist and hold no other right: the
evaluation refuses a login that can change anything, and so does this command.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING, Final

from sage.maintenance._cloud_env import config_from_env, truthy
from sage.storage.postgres.cloud_bootstrap import validate_role_name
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

_EXCESS: Final[str] = """
SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
    OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid)
    OR has_database_privilege(r.oid, current_database(), 'CREATE')
    OR EXISTS (SELECT 1 FROM pg_namespace n
                WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                  AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
    OR EXISTS (SELECT 1 FROM pg_class c
                WHERE c.relnamespace = %s::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm')
                  AND (has_table_privilege(r.oid, c.oid, 'DELETE,TRUNCATE,TRIGGER')
                       OR has_any_column_privilege(r.oid, c.oid, 'INSERT,UPDATE')))
  FROM pg_roles r WHERE r.rolname = %s
"""


class AccessRefused(Exception):
    """The request cannot be carried out safely. Nothing was changed."""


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
        excess = await (await conn.execute(_EXCESS, (vault_id, role))).fetchone()
        if excess is None:
            raise AccessRefused("There is no such login.")
        if grant and excess[0]:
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
