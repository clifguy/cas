# Deploy

Selected procedure.
Read [Runtime selection](references/runtime.md) and [dependencies](references/dependencies.md).

Drive a CAS cloud-profile tenant deploy from "operator wants to ship" to "the CI deploy run
finished and here is its result." The skill is the trigger-and-watch surface over the authoritative
deploy path: a single `workflow_dispatch` on `.github/workflows/infra.yml`, parameterized by the
tenant's GitHub Environment, that runs the full staged bring-up end to end in CI (CAS-ADR-042; the
*CAS Cloud Deployment Discipline*, Principle 1 — "deploys run from committed code, through CI").

**Invoking `/deploy <domain>` is the standing authorization to dispatch that tenant's production
deploy.** The skill fires once the prechecks pass — there is no second confirmation gate. The
safety valve is `--dry-run`, which runs the prechecks and prints exactly what would be dispatched
without firing.

This skill drives a **redeploy of an already-configured tenant**. First-time bring-up is out of
scope (see *Out of scope*); the skill halts if the tenant's Environment does not exist.

## Inputs

`/deploy <domain> [--dry-run] [--allow-red-main] [--update-pgvector-extension]`

For recovery preparation and rollout:

`/deploy <domain> --recovery-run <id> --recovery-attempt <n> [--recovery-preparation <run-id>-<attempt> | --prepare-images-only [--rebuild-recovery]] [--dry-run]`

- `<domain>` — the tenant domain. Resolved to a GitHub Environment via the map below.
- `--dry-run` — inspect preconditions once, report CI readiness and the would-be command, then stop without waiting or dispatching.
- `--allow-red-main` — deploy although CI failed, is unfinished or has no run for this commit, with a visible warning. It does not cover a CI state that could not be read, or any other precondition.
- `--update-pgvector-extension` — set the workflow's `update_pgvector_extension` input, so this deploy's database bootstrap job updates the `vector` extension to the library on the server. Use it only as part of the procedure in `docs/process/postgres-entra-bootstrap.md` (Updating the pgvector extension); the deploy without it never updates the extension.

### Selecting previous images

Use `--recovery-run <id> --recovery-attempt <n>` to roll back to a successful
forward deployment of this tenant. Include `--recovery-preparation <run-id>-<attempt>`
to select a verified preparation of that same source. These flags authorize
recovery only when the caller explicitly requests that rollout.

Use `--prepare-images-only` with the source run and attempt for a scan-only
recovery preparation. Add `--rebuild-recovery` to build the approved
security-patched pair when the original images fail current policy. This
preparation writes image evidence to the tenant registry. It has no apply path.
Retain its exact run and attempt privately. See the [recovery procedure](../../process/azure-deployment.md#image-based-recovery).

### Domain → GitHub Environment map

| Domain | Environment |
|---|---|
| `resurrection.church` | `cor-prod` |
| `cor.org` | `cor-prod` |

`cor.org` is an accepted alias for the same Environment: the deployment's base domain moved to
`resurrection.church`, and the Environment name was kept. Both resolve to `cor-prod`.

This table is the extension point: adding a tenant is adding a row here (and authoring its GitHub
Environment + parameter set, which is out of scope for this skill). A domain not in the table is a
hard halt — never guess an Environment name.

If `<domain>` is missing, ask the caller which tenant to deploy (one focused question), listing the
known domains.

## Preamble — anchor gh to the cas repo

`gh` infers the repository from the current directory's git remote. Host execution calls need an
explicit working directory; directory changes and shell variables may not persist between calls. Resolve the repo slug once and thread it through every `gh` call as
`-R "$repo"` so no call depends on the ambient cwd:

```
repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)
```

Run that from the cas checkout. If it fails (not in the cas repo / gh not authenticated), halt — see
Step 1. Every `gh` command below is `gh -R "$repo" …`.

## Workflow

### Step 0 — Resolve the tenant Environment

Parse `<domain>` from the arguments and look it up in the map. On a miss, halt:
`Unknown tenant domain '<domain>'. Known: resurrection.church, cor.org.` Detect the `--dry-run` flag.

Resolve `env` (e.g., `resurrection.church` → `cor-prod`). Detect `--allow-red-main`,
`--update-pgvector-extension` alongside `--dry-run`.
Read `--recovery-run`, `--recovery-attempt`, `--recovery-preparation`,
`--prepare-images-only` and `--rebuild-recovery` when supplied. Apply the
input combinations in [selecting previous images](#selecting-previous-images)
before checking readiness or dispatching.

### Step 1 — Preconditions

1. **gh auth.** `gh auth status` must succeed. If not, halt: `gh is not authenticated; run 'gh auth login'.`
2. **The deploy ships committed `origin/main`.** CI always deploys `origin/main` HEAD, never a local
   working tree (Discipline Principle 1). `git fetch origin main`, then capture the SHA and subject
   that will deploy: `git rev-parse --short origin/main` and `git log -1 --format='%s' origin/main`.
   Report them — the operator should see exactly which commit is going out.
3. **CI has tested that commit.** The workflow refuses a forward deployment of a commit CI has not
   tested. Ask the same check first, with the full `origin/main` SHA:

   ```
   python3 deploy/source_ci.py "$repo" "$full_sha"
   ```

   It accepts a passing CI run on `main`, or a passing pull-request run that built the images and
   tested exactly the content that landed. The second usually lets a deployment start without
   waiting for `main`.

   - **Accepted:** report the run it names and proceed.
   - **CI on main has not finished, or is being run again:** run the `gh run watch` command it prints
     through the selected host adapter's supported waiting mechanism, discarding its output, then ask
     the check again. Allow 50 minutes in total, then halt and report the run URL.
   - **No run for the commit:** the run can take a moment to appear after a merge. Ask again for up to
     two minutes, then halt.
   - **Anything else:** halt with its message. Never cancel or rerun CI automatically.

   A recovery does not build this commit, so skip this item for one.

   **Dry-run:** ask once, report the answer and do not wait.

   **Explicit override:** with `--allow-red-main`, ask once, report the answer as a warning the
   operator cannot miss, and dispatch with `-f allow_red_main=true`. The override does not cover a
   state the check could not read, and the workflow still refuses that. Use it only when the caller
   supplied it; a refusal or a timeout does not enable it.
4. **Tenant configuration and Environment exist.** Verify the current repository/tenant configuration agrees with the map and resolves the tenant's actual served endpoint and deployment parameter set. A remembered domain, guessed/default URL or absent target evidence is a halt before dispatch; a valid configured tenant is the positive control. Settings that identify the tenant are secrets, whose values cannot be read back. Confirm them by name, and do not halt because a value is hidden: every setting that `docs/process/azure-deployment.md` has the operator set for a tenant must appear in `gh secret list --env "$env" --json name` or `gh variable list --env "$env" --json name`, unless the `SETTINGS_LEFT_BLANK` variable lists it. The served endpoint is `https://sage.<domain>` for the domain in the map. The workflow refuses a blank setting before it builds or changes anything. Then verify the Environment exists. Confirm the resolved `env` is a real Environment:
   `gh api "repos/$repo/environments" --jq '.environments[].name'` must include `env`. If not, halt:
   `Environment '<env>' does not exist; this skill does not bootstrap new tenants.`
5. **In-flight check (warn, do not block).** `gh run list --workflow=infra.yml --event=workflow_dispatch --json status,databaseId --jq '.[] | select(.status=="in_progress" or .status=="queued") | .databaseId'`.
   If a dispatch run is already active, surface it. The workflow serializes per-Environment via its
   `concurrency` group (`cancel-in-progress: false`), so a new dispatch queues behind the active one
   rather than racing — note that, and let the caller decide whether to proceed or wait.

### Step 2 — Dispatch (fire on invocation)

**Dry-run:** print the resolved `env`, the `origin/main` SHA + subject, and the exact command that
*would* run, including any selected pgvector, override or recovery inputs, then stop. Do not dispatch.

Fetch `origin/main` again. If its full SHA changed, report the new SHA and subject and repeat Step 1.3
for it. The workflow checks the commit it actually receives, so a landing after this point cannot
ship untested.

Record the dispatch wall-clock time and dispatch against committed main:

```
dispatched_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
gh -R "$repo" workflow run infra.yml -f environment="$env" --ref main
```

`-f environment=<env>` supplies the `environment`-typed `workflow_dispatch` input; `--ref main`
deploys the committed default branch. With `--update-pgvector-extension`, append
`-f update_pgvector_extension=true` to that command (and show it in the dry-run's would-be
command); without the flag, pass nothing, so the input keeps its `false` default. Do the same with
`-f allow_red_main=true` for `--allow-red-main`.

Map `--recovery-run`, `--recovery-attempt` and `--recovery-preparation`
to `-f recovery_run="$source_run"`, `-f recovery_attempt="$source_attempt"`
and `-f recovery_preparation="$prepared_run_attempt"` when supplied. Map
`--prepare-images-only` and `--rebuild-recovery` to their corresponding Boolean
inputs. Include each resolved selection in the dry-run command. Report the
planned action as preparation, rollback or forward rollout.

### Step 3 — Resolve the run id

`gh workflow run` may return no run id. Record the pre-dispatch run inventory,
checked full SHA, tenant Environment, workflow identity and dispatch timestamp.
Poll the exact repository/workflow/event/branch after dispatch for at most 60 seconds.
Inspect candidate run details, actual `headSha`, event, URL and tenant input/job
Environment; a timestamp or newest-run ordering alone is not identity proof.
Require one uniquely attributable newly created run matching this dispatch.
Concurrent candidates, unavailable input evidence or lookup failure leave run identity
unknown: report the dispatch receipt and candidates, do not dispatch again.

Compare the identified run's actual full `headSha` with the checked SHA immediately.
A mismatch is `DISPATCH_REVISION_MISMATCH`: surface it at once and retain the actual
run/tenant/SHA evidence. The `dispatch` job's log says whether that revision passed the CI check.
Do not retry dispatch or cancel the remote run automatically. Read-only monitoring
may establish its eventual outcome, clearly separated from checked-revision success.

### Step 4 — Monitor to completion

Launch a **silent** polling loop through the selected host adapter's supported execution and waiting
mechanism: zero stdout on non-terminal ticks, exactly one terminal line. Retain its durable local
handle, and set the repository, run and deadline explicitly on every invocation. An ended assistant
turn is not a wakeup mechanism. If cancellation is requested, stop the local watcher and do not
cancel the remote run. A missing waiting, status or cancellation capability blocks this step; never
call another host's tools. Poll
`gh run view "$RUN_ID" --json status,conclusion` every ~30s. The deploy job allows 150 minutes,
including bootstrap. Add five minutes for the build and set the
monitor ceiling to 155 minutes (9300 seconds). For recovery preparation,
allow the preparation job its full 80-minute limit plus ten minutes for
dispatch validation and scheduling. Report preparation success with its exact
run and attempt and the scan outcome. Preparation stops after publishing
private evidence.

On every poll retain and verify the run id, actual full SHA and event. Known
nonterminal states wait within the original monitor deadline; completed states
report their exact conclusion. Retry transient read/parse failures at most three
consecutive times; authentication errors, identity mismatch and unknown status halt
with `DEPLOY_LOOKUP_FAILED`. Do not convert a failed read to a timeout or success.
A completed successful run is reported as checked-revision success only when the
actual SHA matches the gate receipt. Inspect job/step outcomes and preflight output
before claiming each layer ran; a skipped preflight is not proof of deployment.

Terminal results include `DONE success`, `DONE failure`, `DONE cancelled`,
`TIMEOUT`, `DEPLOY_LOOKUP_FAILED` and `DISPATCH_REVISION_MISMATCH`. Keep individual
waits at most 60 seconds and report only meaningful changes. Stopping a local watcher
does not cancel the remote deployment.

### Step 5 — Report

- **`DONE success`** — report: ✅ deploy succeeded, the run URL, and that the preflight gate passed
  (cite the observed preflight step result and its per-layer report). Report
  the served-vault inventory check and whether it included the expected IDs.
  Verify startup errors separately by inspecting the startup logs.
  For preparation, report success only after the selected pair scans and the
  preparation job succeeds. Record its run and attempt for rollback.
- **`DONE failure`** — identify the failing job and step from
  `gh -R "$repo" run view "$RUN_ID" --json jobs` (find the job/step whose `conclusion == "failure"`),
  and tail the failing logs: `gh -R "$repo" run view "$RUN_ID" --log-failed`. Surface the failing
  step by name and the relevant log tail. The preflight step (`Post-deploy preflight gate`) reports
  every layer at once with anti-coincidental controls — if it is the failing step, surface its
  per-layer report so the caller sees all broken layers, not just the first. Always include the run
  URL so the caller can drill in.
- **`DONE cancelled`** — report the run was cancelled (likely a superseding dispatch or a manual
  cancel) with the run URL.
- **`TIMEOUT`** — the loop ceiling elapsed; CI may still be running. Report the run URL and instruct
  the caller to check the run or re-invoke `/deploy` once it settles. Do not dispatch again.

End with a compact status block:

```
STATUS: <succeeded | failed | cancelled | timed_out | unknown | revision_mismatch>
TENANT: <domain> (<env>)
CHECKED_COMMIT: <full-sha> <subject>
ACTUAL_COMMIT: <full-sha or unknown>
RUN: <run url>
```

### Production image verification

`--allow-red-main` affects only the source CI check. It cannot waive the
two final-image scans, receipt verification or serving comparison. For each
run report the attempt and verification outcome. Treat unavailable serving
evidence as pending and flag disagreement explicitly. Follow the
[private evidence procedure](../../process/azure-deployment.md#private-release-evidence)
for an authorized read-only comparison. Never paste receipts into a PR.

## Out of scope

- **First-time tenant bring-up.** The irreducible manual floor (Discipline §"The irreducible manual
  floor") — the one-time CI deploy-identity bootstrap, procuring a domain + wildcard TLS cert,
  publishing the DNS records, and creating the tenant's GitHub Environment + parameter set — is
  manual and out of scope. The skill halts if the Environment does not already exist.
- **DNS publication.** DNS is a manual, provider-agnostic step (Discipline §"DNS is a manual …");
  the deploy emits the records to publish but never scripts a provider.
- **Editing infra or application code.** Changes to `infra/`, `deploy/`, or app code land through
  `/kickoff → /commit → /merge`; `/deploy` only ships what is already on `origin/main`.
- **Data restore.** Image recovery leaves current database and source data in place. Review stored-data compatibility before applying it.
- **Vector-index compatibility.** Older software that creates vector indexes can rebuild them at
  startup in vaults where `migrate_vault` removed them, or in vaults created under software that
  no longer creates those indexes. The service waits for every rebuild before serving vaults.
  Startup can time out, and the operator has no separate command to build them first. Review
  [Postgres runtime guidance](../../process/postgres-local-runtime.md#7-vector-indexes-and-rollback)
  before running `migrate_vault` on a hosted vault or loading a large new vault.
- **Application-role compatibility.** By default SAGE accepts only the role name `Sage.ReadWrite`,
  so deploying the default to a tenant whose role is still named `Sage.Reader` refuses every
  application. Renaming the role first is no remedy while the serving image accepts only the old
  name: SAGE must accept both names before the rename, and until old tokens expire. By default, an
  image from before SAGE accepted `Sage.ReadWrite` refuses every application once the tenant's role
  has been renamed. Before recovering such an image, put the `auth.required_roles` setting that
  accepts both names on `main`; do not rename the role back instead. Review
  [Renaming the application role](../../process/entra-app-registrations.md#renaming-the-application-role).
- **Non-cas repos.** The skill is CAS-specific (the domain→Environment map and `infra.yml` shape).

## Notes

- **Why fire-on-invocation.** Per the caller's standing choice, `/deploy <domain>` is itself the
  authorization to dispatch — analogous to `/commit` authorizing the push. The prechecks (Step 1)
  are the guardrail; `--dry-run` is the look-before-you-leap path when wanted.
- **Always deploys `origin/main`.** The dispatch targets `--ref main`; the local working tree is
  irrelevant to what ships (Principle 1). Report the SHA so the operator sees the artifact.
- **Per-tenant serialization.** `infra.yml`'s `concurrency` group is keyed on the Environment with
  `cancel-in-progress: false`, so two `/deploy resurrection.church` invocations queue rather than race or cancel.
- **Dispatch correlation.** Follow Step 3; timestamps discover candidates but never establish identity by themselves.
- **Adding a tenant.** Add a row to the domain→Environment map. The Environment itself, its
  federated deploy identity, and its parameter set are provisioned out of band (the manual floor).
- **Why the workflow checks CI.** The ruleset does not require a pull request to be up to date with
  `main`, so a landing can be untested against its actual parent. The `dispatch` job settles that for
  the commit it was given. It refuses rather than waits, because a waiting run would hold the tenant's
  concurrency group, which maintenance and migration share.
