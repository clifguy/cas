"""What a database login can do beyond reading, asked of the server itself.

Each check is one query with one boolean answer. Each covers every role the login
could switch to, inherited or not, and every schema of the database rather than a
single vault. ``login`` is the SQL expression that names the login.
"""

from __future__ import annotations

from typing import NamedTuple


class ExcessRights(NamedTuple):
    """The queries that answer whether a login can administer, create or write."""

    administers: str
    can_create: str
    can_write: str


def excess_rights(login: str) -> ExcessRights:
    """Build the checks for ``login``, a trusted SQL expression such as a placeholder."""
    roles = f"SELECT * FROM pg_roles WHERE pg_has_role({login}, oid, 'MEMBER')"  # noqa: S608 -- trusted expression
    schemas = (
        "SELECT oid FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'"
    )
    return ExcessRights(
        administers=f"""
SELECT EXISTS (SELECT 1 FROM ({roles}) r
 WHERE rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication
    OR rolname IN ('pg_write_server_files', 'pg_execute_server_program'))
""",  # noqa: S608 -- trusted expression
        can_create=f"""
SELECT EXISTS (SELECT 1 FROM ({roles}) r
 WHERE has_database_privilege(r.oid, current_database(), 'CREATE')
    OR EXISTS (SELECT 1 FROM ({schemas}) n
                WHERE has_schema_privilege(r.oid, n.oid, 'CREATE')))
""",  # noqa: S608 -- trusted expression
        can_write=f"""
SELECT EXISTS (
  SELECT 1 FROM ({roles}) r CROSS JOIN pg_class c
   WHERE c.relnamespace IN ({schemas})
     AND CASE
       WHEN c.relkind = 'S' THEN has_sequence_privilege(r.oid, c.oid, 'USAGE,UPDATE')
       WHEN c.relkind IN ('r', 'p', 'v', 'm', 'f') THEN
         has_table_privilege(r.oid, c.oid, 'DELETE,TRUNCATE,TRIGGER'
           || CASE WHEN current_setting('server_version_num')::int >= 170000
                   THEN ',MAINTAIN' ELSE '' END)
         -- A right on the whole table counts as one on each column.
         OR has_any_column_privilege(r.oid, c.oid, 'INSERT,UPDATE')
       ELSE false END)
""",  # noqa: S608 -- trusted expression
    )
