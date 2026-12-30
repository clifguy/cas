# Local Postgres runtime for SAGE

SAGE's durable graph and content state externalizes to PostgreSQL in both
deployment targets (CAS-ADR-042). This runbook stands up the **local** target on
macOS (Apple Silicon, Homebrew): a persistent Postgres instance under `launchd`,
the extensions SAGE needs, and the schema bootstrap. Postgres is the storage
port's sole binding (`storage_backend: postgres` in `sage/config.yaml`); §6
covers the schema bootstrap's idempotence and per-vault connection footprint.

> The connection defaults live in the `postgres` block of `sage/config.yaml`
> (host `null` ⇒ local unix socket, user `null` ⇒ the OS user via peer auth,
> database `sage`). No password is needed for a local socket; for any TCP/hosted
> endpoint the password is read from `$SAGE_PG_PASSWORD`, never from a file.

## 1. Install

```sh
brew install postgresql@17   # server + contrib modules (incl. pgstattuple)
brew install pg_repack       # optional: online bloat reclamation (used later)
```

Build the `vector` extension from source, at the release `versions.json` declares
(`postgres.pgvector`), against this server:

```sh
release="$(jq -er .postgres.pgvector versions.json)"
git clone --depth 1 --branch "v$release" https://github.com/pgvector/pgvector.git
cd pgvector
make PG_CONFIG=/opt/homebrew/opt/postgresql@17/bin/pg_config
make install PG_CONFIG=/opt/homebrew/opt/postgresql@17/bin/pg_config
```

Homebrew's `pgvector` formula is not used: it follows upstream, and its builds
cover only the Postgres majors that formula currently supports, which need not
include this one. Reinstalling or upgrading `postgresql@17` can remove the
library, because `make install` writes into that formula's directories; rebuild
if the extension disappears.

Installing a new library does not update databases that already have the
extension: each keeps the release it was created or last updated at until it is
updated in place. After a rebuild, update every such database and confirm the
version it reports:

```sh
psql -X -At -d postgres -c "SELECT datname FROM pg_database WHERE datallowconn" |
while IFS= read -r db; do
  if [ -n "$(psql -X -At -d "$db" -c "SELECT 1 FROM pg_extension WHERE extname = 'vector'")" ]; then
    psql -X -At -q -d "$db" -c "ALTER EXTENSION vector UPDATE" \
      -c "SELECT current_database(), extversion FROM pg_extension WHERE extname = 'vector'"
  fi
done
```

The query includes `template1` when it carries the extension, since every new
database is copied from it. Each output line, `<database>|<release>`, should
name the release `versions.json` declares; a database already at that release
also prints a notice saying so. The suite cannot catch a database left behind:
it checks the library, and it runs against throwaway databases that are created
at the current release.

`pgvector` and `pg_repack` must be built for the **same** Postgres major version
as the running server. If you upgrade the server major version, rebuild pgvector
and reinstall pg_repack.

CI and the deployed server run the same declared release. The suite warns when the
installed library differs from the declaration, and fails when the server offers
no `vector` extension at all.

`pgvector` must also be **0.8.0 or later**, the oldest version supported. This
release uses nothing 0.8.0 added, but nothing older is tested, and a rollback can
bring back a SAGE release that searches through the HNSW iterative scan, which 0.8.0
added. Opening a vault refuses a server whose
installed library is older, naming the version it found. The check runs per vault,
so on an older library the server still starts but skips **every** vault: the
roster comes back empty, and each vault's skip reason in the startup log names the
pgvector version and the floor.

## 2. Run it under launchd

```sh
brew services start postgresql@17
```

`brew services` registers a `launchd` agent, so the server starts at login and
stays up. It listens on `localhost:5432` and a local unix-domain socket;
Homebrew initializes the cluster with your OS user as a superuser, so socket
connections authenticate by peer with no password.

Confirm it is up:

```sh
pg_isready            # "/tmp:5432 - accepting connections" (or your socket dir)
```

## 3. Create the SAGE database

```sh
createdb sage
```

## 4. Enable extensions + create the schema

The bootstrap is idempotent — it enables the extensions and creates every table
and index, and is safe to re-run. Replace `myvault` with the configured vault id;
`--schema` is required and `public` is refused:

```sh
# Reads the postgres block from sage/config.yaml (socket, database `sage`),
# enables `vector` + `pgstattuple`, and creates the graph + content schema:
.venv/bin/python scripts/bootstrap_postgres.py --schema myvault
```

To also enable `pg_repack` (the online-repack capability a later content-store
adapter uses), pass the full extension list:

```sh
.venv/bin/python scripts/bootstrap_postgres.py \
    --schema myvault --extensions vector,pgstattuple,pg_repack
```

Verify:

```sh
psql sage -c '\dx'   # vector, pgstattuple (and pg_repack if enabled)
psql sage -c '\dt myvault.*'   # documents, edges, staging_edges, document_tags, chunks
```

## 5. A throwaway database for the test harness

The whole suite requires a real Postgres named by `SAGE_TEST_PG_DSN` -- storage
is the storage port's sole binding, so every uninjected service construction
(not just the dedicated storage tests) opens it. When the variable is unset,
the root conftest pins storage to an unresolvable sentinel host instead of
falling back to the local `sage` socket, so an accidental open fails fast
rather than touching live data; most of the suite then fails outright instead
of skipping. Point the variable at a **separate** throwaway database — never
the working `sage` database:

```sh
createdb sage_test
.venv/bin/python scripts/bootstrap_postgres.py \
    --dsn "postgresql://localhost:5432/sage_test" --schema test_bootstrap

export SAGE_TEST_PG_DSN="postgresql://localhost:5432/sage_test"
.venv/bin/pytest tests/                     # default tier: parallel, no model weights
```

**The DSN must name a host explicitly.** A socket-form conninfo like
`postgresql:///sage_test` is valid libpq -- and works for a direct connection,
which is why the bootstrap command above accepts it -- but the harness does not
hand the DSN to libpq whole. It decomposes it (`conninfo_to_dict`) and reads the
host as a discrete field when composing the stack config, and a socket-form DSN
carries no host key at all, so storage binds to host `None`. The run then starts
normally and every storage-backed test fails at setup with
`psycopg.OperationalError: failed to resolve host None`, which reads as broken
code rather than a bad connection string. Use the form above; the no-port
`postgresql://localhost/sage_test` works too. A loopback TCP connection still
authenticates as the OS user under the default Homebrew configuration, so no
password is needed -- and note that CI's `postgres:postgres@localhost` form
names a role its service container creates, which a local install does not have.

The suite runs in two tiers. The **default tier** is everything except the
tests that load a large real model; `pyproject.toml` runs it in parallel
(`-n auto --dist loadfile` via `addopts`, with `auto` sized by CPU count
bounded by the server's `max_connections` -- three on a 14-core workstation
against the default ceiling of 100). Pass `-n 0` for a
serial run when debugging. The **real-model tier** is opt-in and CI never runs
it. It has two parts. The Qwen3 MLX tests load the model `sage/config.yaml`
ships and hold most of the machine's memory while they run. Run them when a
change touches `sage/adapters/abstraction_qwen3.py`:

```sh
SAGE_TEST_REAL_MODELS=1 .venv/bin/pytest -n 0 tests/sage/test_adapters.py -k Qwen3
```

The reranking test loads the model pinned in
`scripts/private_evaluation/reranking.py`, which must already be in the local
cache. Run it when a change touches that file or upgrades
`sentence-transformers`, `transformers` or `torch`:

```sh
SAGE_TEST_REAL_MODELS=1 .venv/bin/pytest -n 0 tests/sage/test_reranking.py -k pinned_model_prefers
```

A machine-wide lock file serializes real-model runs, so a second one waits
rather than exhausting unified memory, and the Qwen3 model is unloaded as soon
as its test class finishes. The nomic embedding tests are cheap (seconds, well
under a gigabyte) and stay in the default tier, locally and in CI.

`SAGE_TEST_PG_DSN` names a **maintenance** database on a server, not the
database the tests actually run against. At session start the harness derives a
private, per-process database on that same server — `sage_test_db_<hex>` — via
`CREATE DATABASE`, seeds its extensions, and rewrites `SAGE_TEST_PG_DSN` in the
process environment to point at it; the private database is dropped at session
end. Orphans a crashed run left behind are swept at the next session start,
but only once they are over an hour old: a sibling process holds no
connection to its freshly created database until its first storage test, so
age rather than liveness is what keeps a concurrent run's database safe. This
is what lets **many pytest processes -- xdist workers or separate sessions --
run against the same `SAGE_TEST_PG_DSN` concurrently** without colliding on
the shared `test_vault` schema. The `createdb sage_test` + bootstrap above is
unchanged: `sage_test` becomes the maintenance database the harness connects to
in order to create each per-process database. Within each per-process database
the harness still creates and drops its own disposable `sage_test_*` schemas
and per-test vault schemas.

The private evaluation tests also start whole **private servers**, each with its data
and socket in its own `/tmp/pe-*` directory, and create read-only
`sage_test_reader_*` roles on the shared server. `Ctrl-C` cleans up all of these. A
run that is terminated or killed, as a timeout does, cleans up nothing, and its
private server keeps running. The next test session on the same machine reclaims:

- **Private servers**, at once. A running test holds a lock on its directory, so
  only a directory whose test has ended is touched. The server is stopped, the
  shared memory segment it started with released, and the directory removed.
- **Roles**, once their names show that they are over an hour old, if they hold no
  privileges in any database. A role with no time in its name is left alone.

A server that was itself killed outright, rather than orphaned, also leaves things
that nothing reclaims before a restart: `/dev/shm/PostgreSQL.*` files on Linux, and
about 140 semaphores on macOS (`ipcs -s`), which allows 87,381 (`sysctl
kern.sysv.semmns`). Hundreds of such servers would have to be killed before no new one
could start.

A sweep that is itself interrupted is finished by the next one. If a directory
cannot be reclaimed safely, it is kept, the tests continue, and a warning says
`kept abandoned test directory`, with the reason:

- *another process still uses it*: something from the killed run is still running.
  Let it finish, or stop that process, then run any test again.
- *the server's shared memory is in use or could not be checked*: a child of the
  server may still be writing. List the candidates with
  `ps -axww -o pid,ppid,command | grep 'postgres:'`. A child whose server has died
  has 1 in the second column and a command that starts with `postgres:`. Stop only
  such a process, with `kill -QUIT <pid>`, then run any test again. Any other parent
  means that its server is alive, and stopping a child of the live server restarts
  that server. A command that shows `-D` is a server itself, so leave it alone. Do
  not delete the directory first, because it holds the only record of which segment
  was the server's.

macOS allows only 32 shared memory segments (`sysctl kern.sysv.shmmni`), and every
PostgreSQL server needs one to start, including the one that holds live data. List
them with `ipcs -mop`. The seventh line of `postmaster.pid` in a server's data
directory gives that server's key, in decimal, and its segment id. A segment may be
an orphan only if `NATTCH` is 0, no process has its `CPID`, and no server's
`postmaster.pid` names it. Remove one with `ipcrm -m <id>`. If you cannot tell,
leave it: a restart clears them all.

The connecting role must be able to `CREATE DATABASE` and `CREATE EXTENSION`
(the local superuser role and CI's `postgres` role both do).

**One caveat about running the suite beside live work.** Per-process databases
isolate the *data*, but a few reclaim assertions in
`tests/sage/test_content_store_postgres.py` depend on a server-wide property:
`VACUUM FULL` cannot remove a dead tuple while any transaction holding an
assigned id that predates the deletion is still open, in **any** database on the
server. Those tests wait out the transactions already open when they start,
which clears in a tick for sibling workers. A long single-statement utility
against a live vault — a content-store optimize, a vault teardown — held open
across that window will make them wait instead, and past their ceiling they fail
naming the backend and its query rather than failing opaquely. Prefer not to run
one concurrently with the suite; if a failure names a backend in your working
database, that is what happened.

## 6. Storage binding and per-vault connection footprint

The `storage_backend` key in `sage/config.yaml` is the storage port's sole
binding: `postgres` (the only value) binds the graph and content stores to
the Postgres adapters over the `postgres:` block above. A config still
carrying a retired value (e.g. `embedded`) fails loud at startup.

Each vault's rows live in a schema named by its vault id, bootstrapped
idempotently at vault open. The vault id must therefore be a valid schema
identifier of at most 63 bytes (`^[a-z_][a-z0-9_]*$`); a vault whose id is not fails loud at
startup and is skipped. Each vault opens its own connection pool
(`min_pool_size`/`max_pool_size` from the `postgres:` block), so N vaults hold
at least N idle connections. Ingest adds up to `max(2, max_pool_size)`
short-lived sessions per vault for source reservations and cleanup. They use
the same connection factory as the pool, and are released at registration
or when cleanup finishes. Budget N×(`max_pool_size` + `max(2, max_pool_size)`)
under load. Five busy vaults at the default pool size of ten could use
all 100 default server connections. Allow room for other sessions and
reserved slots when sizing the pools.

The next vault open creates `source_removals` through the normal bootstrap.
A failed ingest records a pending removal before unlinking its copy. On
POSIX filesystems a later ingest can clear an interrupted removal after
obtaining an exclusive lock on the source root, which a live removal holds
shared. Where directory locking is unavailable, an unresolved row keeps
that name unavailable. The audit reports files independently of these rows.

There is no config-flip rollback path to a file-based fallback: Postgres has
carried all live load since the 2026-06-10 cutover, and the file-based
fallback binding was retired once that track record was established.
Recovering from a bad Postgres state is a restore from the scheduled backup
(`postgres-backup-restore.md`), not a binding flip.

## 7. Vector indexes and rollback

Semantic search ranks by exact distance and reads no vector index, so a new vault
gets none. A vault an earlier release provisioned keeps the two that release built,
`idx_chunks_embedding_hnsw` and `idx_document_surface_embedding_hnsw`, until
`migrate_vault` runs on it. The migration reports `drop_unread_vector_indexes` when
it drops them. Each drop needs its table to itself for a moment and waits at most
five seconds for it; a busy vault can answer `statement_timeout`, and the call is
then repeated.

**Rolling back to an earlier release** concerns every vault without the two indexes: one
`migrate_vault` has run on, and one created under this release. Any other vault needs
nothing here. An earlier release builds whichever index is missing when it opens the
vault, in one transaction that blocks every search and write on the vault until the
build ends. Vaults are opened one after another while the server starts, so no vault
answers until the last of those builds is done. Build both first, while the current
release is still serving, once for each vault without them:

```sh
psql -X -v ON_ERROR_STOP=1 -d sage \
  -c "SET search_path = myvault, public" \
  -c "SET maintenance_work_mem = '1GB'" \
  -c "CREATE INDEX CONCURRENTLY idx_chunks_embedding_hnsw ON chunks USING hnsw (embedding vector_cosine_ops)" \
  -c "CREATE INDEX CONCURRENTLY idx_document_surface_embedding_hnsw ON document_surface USING hnsw (embedding vector_cosine_ops)"
```

Size `maintenance_work_mem` to the server: 1 GB suits a workstation. Then
confirm that both are valid:

```sh
psql -X -d sage -c "SELECT indexrelid::regclass, indisvalid FROM pg_index
  WHERE indexrelid IN ('myvault.idx_chunks_embedding_hnsw'::regclass,
                       'myvault.idx_document_surface_embedding_hnsw'::regclass)"
```

An interrupted concurrent build leaves an invalid index under the name, and the
earlier release would accept it as present. Drop an invalid one with
`DROP INDEX CONCURRENTLY myvault.<index>` and build it again. Do not run
`migrate_vault` between the build and the rollback, because it drops both again.

**On the hosted deployment** that rebuild is not available: nothing gives an operator
an SQL session on its database. Run `migrate_vault` on a hosted vault only once no
return to an earlier release is expected, and after that fix a problem with a new
release. Holding it back does not cover a vault created under this release, so load a
large new one only once no return is expected either. An earlier release deployed
anyway builds the missing indexes itself while it starts, and answers for no vault
until it has finished. If the platform's startup limit ends the container first, the
build under way is rolled back and the next start begins it again, so one large vault
can keep the whole server from starting.

## Notes

- **Backups:** follow the [backup and restore guide](postgres-backup-restore.md)
  and the host's private schedule. Check that database dumps, cluster globals
  and vault sources are covered and that Time Machine excludes the live data
  directory. Recheck after replacing or moving that directory.
- **Stop / restart:** `brew services stop postgresql@17` /
  `brew services restart postgresql@17`. Logs: `~/Library/LaunchAgents` plus the
  Homebrew log under `$(brew --prefix)/var/log`.
- **Data location:** the cluster lives under `$(brew --prefix)/var/postgresql@17`
  — outside this repository and outside cloud-synced directories, consistent with
  the database-file placement rule.
- **Hosted target:** the same schema bootstrap provisions a managed endpoint;
  there the connection is TCP with `sslmode=require` and a password from
  `$SAGE_PG_PASSWORD`. That cutover is out of scope here.
