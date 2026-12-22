# Backing up and restoring the local SAGE Postgres database

## Choose a recovery plan

Record the active scheduler, destinations, retention, maximum acceptable data
loss and last successful restore in a private host guide. Check the installed
job and its latest completed backup before diagnosing a gap or installing a
scheduler. A manual dump directory can be unrelated to the scheduled job.

Recover each authoritative database from a custom-format dump, its cluster
roles, memberships and tablespaces from a globals export, and the vault source
tree from file backup. Record the original bootstrap role (query
`SELECT rolname FROM pg_roles WHERE oid = 10`), locale, runtime and extension
versions. Keep the guide, recovery credentials and configuration recoverable
independently of the machine. Protect dumps like production data.

Choose one scheduler. A daily job can lose about a day of changes between
successful runs. Shorten the interval if that is unacceptable. Alert on
failures and overdue backups, including a job that never starts. Rehearse
recovery into a fresh cluster quarterly and after changes to roles, storage
or backup tooling. Record elapsed times and compare them with the site's
recovery objective.

## Option A — Restic with offsite storage

1. Use a private staging directory (mode 0700 and `umask 077`). Prevent
   overlapping runs. Dump each database with `pg_dump -Fc -Z 0` and export
   `pg_dumpall --globals-only --no-role-passwords` once per cluster.
   Write temporary files, rename on success and stop on any failure.
   Reset passwords separately for roles that need password authentication.
2. Include all final dumps, globals and vault sources in one encrypted
   snapshot. Exclude only reproducible files. Separate database dumps and
   the filesystem capture have different snapshot times. Quiesce writers
   when recovery requires a single consistent point across them.
3. Check the snapshot ID, paths and timestamp in the repository. Preview
   retention with `restic forget --dry-run` using the scheduled selection
   and policy. Restic groups by host and paths by default. Adding a file
   can leave earlier groups on independent retention schedules. Review
   each group before allowing expiry. Record success only after completion.
4. Follow the Time Machine checks below where applicable, substituting the
   actual staging path. Recover with `restic restore "$SNAPSHOT" --verify
   --target "$EMPTY_PRIVATE_DIR"` and use files from that one snapshot
   in section 4. Older snapshots may need separately recovered globals.

## Option B — Local reference runner and Time Machine

`scripts/backup_postgres.py` writes two files per run into the backup folder:

- `sage-<stamp>.dump` — `pg_dump -Fc` of the SAGE database. The custom format is
  selective, layout-independent, and the input `pg_restore` consumes.
- `globals-<stamp>.sql` — `pg_dumpall --globals-only`: cluster roles and
  tablespaces (not per-database content), needed so a restored database has its
  owning role.

`<stamp>` is `YYYYMMDDTHHMMSSZ` (UTC), with one-second resolution. Serialize
runs and avoid reusing a timestamp. The globals file can contain password
verifiers. Restrict access to the pair. Each `pg_dump` takes a consistent
database snapshot during ingest. The runner prunes runs beyond `--retain`
(default 14) and ignores any file that does not match the backup naming.

Manual run (also the smoke test):

```sh
umask 077
.venv/bin/python scripts/backup_postgres.py            # default ~/sage_vaults_backups
```

## 1. Schedule the reference runner under launchd (option B only)

The agent fires **thrice daily — 02:00, 12:00, 18:00 local**. The checked-in
plist `scripts/launchd/local.cas.sage.postgres-backup.plist` is a template with
`{{...}}` placeholders; substitute your host paths and install it:

```sh
set -e
REPO="$HOME/repos/cas"                  # your cas checkout
PLIST="$HOME/Library/LaunchAgents/local.cas.sage.postgres-backup.plist"
BACKUP_DIR="$HOME/sage_vaults_backups"  # Time-Machine-covered (see §3)
LOG_DIR="$HOME/Library/Logs/sage"
umask 077
mkdir -p "$BACKUP_DIR" "$LOG_DIR"
chmod 700 "$BACKUP_DIR" "$LOG_DIR"

sed -e "s|{{PYTHON}}|$REPO/.venv/bin/python|g" \
    -e "s|{{REPO}}|$REPO|g" \
    -e "s|{{BACKUP_DIR}}|$BACKUP_DIR|g" \
    -e "s|{{LOG_DIR}}|$LOG_DIR|g" \
    "$REPO/scripts/launchd/local.cas.sage.postgres-backup.plist" \
    > "$PLIST"

# The runner calls pg_dump and pg_dumpall by name under launchd.
PG_BIN="$(brew --prefix postgresql@17)/bin"
plutil -insert EnvironmentVariables -dictionary "$PLIST"
plutil -insert EnvironmentVariables.PATH -string "$PG_BIN:/usr/bin:/bin:/usr/sbin:/sbin" "$PLIST"
plutil -lint "$PLIST"
launchctl bootstrap gui/$(id -u) "$PLIST"
launchctl enable gui/$(id -u)/local.cas.sage.postgres-backup
```

Start one run when idle. Repeat the print command until this run has
finished with exit code zero. Confirm both files are fresh, nonempty
and have the same timestamp. Inspect the error log before accepting them.

```sh
launchctl kickstart gui/$(id -u)/local.cas.sage.postgres-backup
launchctl print gui/$(id -u)/local.cas.sage.postgres-backup
```

```sh
ls -la "$BACKUP_DIR"                    # a fresh sage-*.dump + globals-*.sql pair
cat "$LOG_DIR/sage-postgres-backup.err.log"
```

To remove or update the agent: `launchctl bootout gui/$(id -u)
"$HOME/Library/LaunchAgents/local.cas.sage.postgres-backup.plist"`, then re-run
the install block.

## 2. Exclude the live data directory from Time Machine

Confirm the live path with `SHOW data_directory`. Exclude the live cluster
from Time Machine. A copy of open files cannot substitute for a database
backup. For the default Homebrew location, use a fixed-path exclusion.

```sh
DATA_DIR="$(brew --prefix)/var/postgresql@17"
sudo tmutil addexclusion -p "$DATA_DIR"
tmutil isexcluded "$DATA_DIR"   # -> [Excluded]
```

An item exclusion (`tmutil addexclusion "$DATA_DIR"` on the confirmed
directory) also works. It follows that directory. Recheck exclusions after
recreation, migration or a major upgrade.

## 3. Confirm the backup folder and vault tree ARE covered

The dump folder and the vault source tree must be *included* in Time Machine
(i.e. not excluded, and not under an excluded parent):

```sh
tmutil isexcluded "$HOME/sage_vaults_backups"   # -> [Included]
tmutil isexcluded "$HOME/sage_vaults"           # -> [Included]
```

If either reports `[Excluded]`, remove the exclusion with
`sudo tmutil removeexclusion -p <path>` (or adjust Time Machine Options in System
Settings).

## 4. Restore

Start with a trusted backup. Keep the original files intact and restore to
an empty isolated destination. On a replacement host, use only the package
installation and build instructions in [local runtime](postgres-local-runtime.md)
section 1 for `postgresql@17`, the pgvector release in `versions.json` and
required extensions. For a drill, skip in-place extension updates and
service startup. Use an isolated host if the packages are missing on a
machine serving live traffic.

1. Initialize the fresh cluster with the source bootstrap role as the
   bootstrap superuser. A different bootstrap role can cause an explicit
   `GRANTED BY` clause to fail even when the named grantor is a superuser.
   Inspect tablespace locations and remap them to isolated paths as needed.
2. Start only the fresh cluster with a private Unix socket, no TCP listener
   and an explicit port. Set `PGHOST` to the socket directory, `PGPORT` to
   that port and `PGUSER` to the bootstrap role. Clear any `PGHOSTADDR`
   and `PGSERVICE` overrides. Confirm `SHOW data_directory` on the postgres
   database returns the isolated path before applying any changes.
3. Review a working copy of the globals SQL. Omit only the duplicate
   `CREATE ROLE` for the existing bootstrap role. Keep its attributes,
   memberships and grantors. Connect as that role. With the verified socket,
   port and user set in the environment, run the following for one database.
   Repeat the restore line for each additional archive in that cluster.

```sh
set -e
psql -X -v ON_ERROR_STOP=1 -d postgres -f "$REVIEWED_GLOBALS"
pg_restore --exit-on-error --create -d postgres "$DATABASE_ARCHIVE"
```

4. The archive creates its original database and restores database-level
   privileges. On error, stop and investigate before retrying in another
   fresh cluster. Verify roles, memberships, owners, database grants,
   extension versions, valid indexes and representative row counts. Test
   access as the application role. Verify the matching vault source tree
   in isolation and check references before switching any service over.
   Stop the rehearsal cluster and remove its private scratch files.
5. For actual recovery, restore required credentials, configuration and
   vault paths, recheck backup exclusions and run application smoke tests
   before resuming writes. Confirm the next scheduled backup completes.

The automated round trip below checks recovery of a sentinel row in a
throwaway database on an existing cluster. It does not exercise globals,
offsite retrieval, vault files or a fresh cluster.

```sh
SAGE_TEST_PG_DSN=postgresql://localhost:5432/sage_test \
    .venv/bin/pytest tests/sage/test_backup_postgres_roundtrip.py -v
```

The host is explicit because the test harness reads it as a discrete field; a
socket-form DSN leaves it unset and the test fails against host `None`. See
`docs/process/postgres-local-runtime.md` §5.
