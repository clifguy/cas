# Postgres Entra bootstrap — operator doc

The cloud deployment profile (CAS-ADR-042) runs its durable graph and content state
on an Azure Database for PostgreSQL Flexible Server with **password authentication
disabled and Microsoft Entra authentication enabled**. Each workload authenticates
as *itself* — the SAGE and CAS BFF container apps present a managed-identity Entra
access token and the libpq `user` is the identity's own name (`id-sage-<env>`,
`id-cas-bff-<env>`) — and each **self-bootstraps its own schema at startup** (SAGE
one schema per vault, the BFF its session schema). No password is stored anywhere.

Two prerequisites must exist on the live server before that works, and neither is
expressible as declarative ARM: a **database role per managed identity** (created
with `pgaadauth_create_principal`) and the **extensions** the storage adapters
require. The `pgaadauth_*` administration functions live only in the server's
built-in `postgres` maintenance database, so the bootstrap creates the roles and
grants there; the extensions are per-database and are created on the application
database itself. This is **provisioning-as-code, not a hand-run runbook** (CAS
Cloud Deployment Discipline, Principle 3): the executable substance is the codified
bootstrap, and this doc records only the operator steps around it.

## What the deploy declares

The Bicep deployment already declares everything the bootstrap needs:

- A dedicated **bootstrap identity** `id-pg-bootstrap-<env>`, set declaratively as
  the server's Entra **administrator** (no deploy-time object id required).
- A Container Apps **Job** `job-pg-bootstrap-<env>`, in the VNet-integrated Container
  Apps environment so it can reach the private server, running as that bootstrap
  identity and invoking the committed `sage.storage.postgres.cloud_bootstrap`
  entrypoint (it reuses the SAGE image, which already carries the driver and the
  Entra credential library).

The job is **idempotent** — re-running converges: extension creates are
`IF NOT EXISTS`, role creation is guarded by an existence check, and grants are
re-grantable.

## Trigger (the operator step)

The job is declared by the deploy and **started** on bring-up. Resolve the
environment coordinates into shell variables — no identifier literal lives in this
doc — then start the job and watch it complete:

```bash
ENVIRONMENT_NAME="prod"
RG="rg-cas-${ENVIRONMENT_NAME}"

az containerapp job start -g "$RG" -n "job-pg-bootstrap-${ENVIRONMENT_NAME}"

az containerapp job execution list -g "$RG" -n "job-pg-bootstrap-${ENVIRONMENT_NAME}" \
  --query '[0].properties.status' -o tsv
```

To enrol the login of a [hosted evaluation](hosted-evaluation.md), set
`EVALUATION_DB_ROLE` on the job before starting it. The job creates that login and
grants it nothing.

## Least privilege

The two application roles receive **`CONNECT, CREATE ON DATABASE` and nothing more**.
They are deliberately **not** added to `azure_pg_admin` (the broad
server-administration role). `CREATE ON DATABASE` is exactly what each app needs: at
startup it creates and *owns* its own schema(s), so table and index rights follow
ownership with no further grants.

The extensions are pre-created **as the administrator** by the job:

- `vector` (pgvector) backs the content store's embedding column.
- `pgstattuple` backs bloat measurement.

Both are **untrusted** extensions on this server, so only a member of `azure_pg_admin`
may create them — the unprivileged application roles cannot. The privilege is enforced at
the `CREATE EXTENSION` command level, so an idempotent `CREATE EXTENSION IF NOT EXISTS`
issued by an application role is rejected regardless of whether the extension already
exists. The workloads therefore **do not issue `CREATE EXTENSION` at all** under managed
identity: each self-bootstrap creates only its own (owned) schema and tables and relies on
the administrator having pre-created the extensions.

The job creates the extensions on the **application database itself** — the same
database the workloads connect to — and then **verifies each is present there** before
returning. Extensions are per-database, so the verification guarantees the extension the
content store needs is installed in the database the workloads open (the connection pool's
pgvector type registration needs `vector` present, not self-created); a create that landed
in a different database fails the job loud, naming the database and the missing extension,
rather than surfacing later as a vault that fails to load.

## pgvector version report

After verifying the extensions, the job prints one read-only report line for the
application database:

```text
pgvector version report: database='sage' installed=0.8.0 library=0.8.0 declared=0.8.7 status=library-behind
```

`installed` is the database's `pg_extension.extversion`, `library` the server's
`pg_available_extensions.default_version`, and `declared` the `postgres.pgvector` release in
`versions.json`, which the template passes to the job. The status is one of:

- `current` — the installed version is at or past the declared release.
- `installed-behind` — the server's library has the declared release but this database
  still runs an older one. A database keeps the version it was created or last updated at.
- `library-behind` — the server's library is older than the declaration, so no extension
  update can reach the declared release: the declaration follows the release Azure ships
  (see [shared version parity](shared-version-parity.md)), so either Azure has not yet
  shipped it to this server or the declaration moved too early. The database may still
  trail its own library; the hint below says so.
- `declared-unknown` or `unknown` — the declaration was absent, or a version was not
  numeric; the versions read are still printed.
- `unreadable` — the version read failed; the line names only the error class.

Whatever the status, when the installed version is older than the server's library the
line ends with `(update manually: ALTER EXTENSION vector UPDATE)`.

The deploy run shows this line in its last step, read back from Log Analytics once
ingestion catches up, and raises a warning annotation for `installed-behind` or
`library-behind`. That step is report-only: it runs whenever the bootstrap succeeded and
can never fail the deploy. If ingestion is slow, its notice says so; if the query itself
fails, the notice carries the Azure CLI's error code instead. The log is public, so neither
names the workspace or the job. To read the line later, use the `logAnalyticsCustomerId` and
`bootstrapJobName` outputs of the tenant's deployment:

```bash
az monitor log-analytics query --workspace "$LOG_CUSTOMER_ID" --analytics-query "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1d) | where ContainerJobName_s == '$BOOTSTRAP_JOB' | where Log_s startswith 'pgvector version report:' | order by TimeGenerated desc | project Log_s | take 1" --output tsv
```

Without the opt-in below the job never updates the extension. When the line carries the
update hint, the step also raises a notice pointing at that opt-in.

## Updating the pgvector extension

A database keeps the `vector` extension at the version it was created or last updated
at; a newer library on the server changes nothing until `ALTER EXTENSION vector UPDATE`
runs in that database. The deploy runs it for you when asked:

1. Confirm the bump needs no other step. `ALTER EXTENSION vector UPDATE` is a catalog
   change that takes a short lock on the extension's objects and does not rewrite vector
   data or indexes; patch and minor pgvector releases need no reindex, but read the
   release notes for the versions you are crossing before you run it.
2. Deploy the tenant with the `update_pgvector_extension` input set: through the deploy
   procedure, `/deploy <domain> --update-pgvector-extension`, which keeps its prechecks
   and passes `-f update_pgvector_extension=true` to the dispatch. The template passes it to the bootstrap job as `PGVECTOR_UPDATE=true`, and that
   deploy's bootstrap run issues the update in the application database after verifying
   the extensions and before the `pgstattuple` EXECUTE grants and the version report.
   (The roles and their database grants are set up earlier, on the maintenance database.)
3. Read the report line in the deploy's last step. It reads the updated state: `installed`
   now matches `library`, and the status is `status=current`, or `library-behind` without
   the hint when the server's library is still short of the declaration. The job's log also
   carries `pgvector extension update: applied in database '<name>'`.

If the update fails, the bootstrap job fails with the Postgres error, so the deploy stops
before app-tier convergence; nothing after the update runs. An extension that is already
current takes the update as a no-op, so re-running is safe.

The setting is part of that deploy's template: it stays on the job until the next
successful deploy, which leaves the input unset and writes it back to `false`. Until then,
every start of the job, by hand or by a migration rollback, runs the update again and
moves the extension to whatever library the server has at that moment, not only to the
version this deploy saw. Follow an opt-in deploy with a default one. A database migration
in its copying phase blocks deploys, so do not opt in while a migration is pending: its
rollback would start the job with the setting still on. The database-migration job, which
reuses the bootstrap on its target server, never carries the setting itself: a migration
only copies data.

## Verify

Roll (or restart) the SAGE container app so it opens fresh connections under
the newly provisioned role. Inspect the unfiltered startup log for the new
revision, including the lines before the banner:

```bash
az containerapp logs show -g "$RG" -n "ca-sage-${ENVIRONMENT_NAME}" --tail 200
# With the validation vault provisioned, expect: vaults loaded (1): cloud_validation
```

A `vaults loaded (0)` banner is inconclusive. Both an empty tenant and a
failed database connection can produce it. If you see
`Could not list vault schemas`, investigate the connection failure before
proceeding. The log can
show the error message without naming the `OperationalError` exception.

On a new tenant, create the validation vault as described in
[step 5 of the SharePoint runbook](sharepoint-vault-source.md#5-create-the-validation-vault-and-verify).
Verify that `list_vaults` includes `cloud_validation` and `get_vault_config`
returns its stored configuration after the restart. Successful creation and
readback demonstrate that the cloud profile can authenticate to Postgres
and serve the vault (CAS-ADR-064).
