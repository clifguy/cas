# Azure deployment

The CAS cloud deployment profile (CAS-ADR-042) is provisioned with Bicep
under [`infra/`](../../infra/) and deployed by the
[`infra`](../../.github/workflows/infra.yml) GitHub Actions workflow. Deploys
run from committed code through CI: an operator triggers the workflow and selects
the target tenant, and the run carries out the full staged bring-up. This runbook
is the deployment entry point and the one-time per-tenant setup the workflow
depends on. The staged ordering the run encodes is in
[`cloud-deploy-stages.md`](cloud-deploy-stages.md).

The [subscription template](../../infra/main.bicep) manages the resource
group and its modules. The role setup creates the group before dispatch.
PR validation compiles the templates. Dispatch builds the images and either
prepares them or deploys them. Configure the identity and registry first.
A missing push produces no manifest metadata and blocks both paths.

The *deploy* identity bootstrapped below is distinct from the *runtime* auth
identities. The Entra app registrations the cloud profile authenticates with —
SAGE as an OAuth resource server and the CAS BFF as a confidential client — are
a separate one-time bootstrap documented in
[`entra-app-registrations.md`](entra-app-registrations.md).

## Per-tenant parameterization

One tenant = one parameter set (the CAS Cloud Deployment Discipline). Everything
tenant-specific — the tenant and subscription identifiers, the deploy-identity
client id, the resource group, region, domain, audiences, object ids, and
document-library coordinates — is **configuration carried by the tenant's GitHub
Environment**, never code. Identity GUIDs and secrets stay out of the repository
and are supplied at deploy time. [`infra/main.bicepparam.example`](../../infra/main.bicepparam.example)
documents the full parameter surface; the deploy supplies each value from an
environment-scoped variable. Adding a tenant is authoring an Environment and its
variable set, not editing the stack.

### Hosted abstraction model

The cloud profile generates abstracts with the Claude model named by the
`abstractionModel` default in [`infra/main.bicep`](../../infra/main.bicep). It
is the only declared default: the container-apps module requires the value from
its caller, and no tenant overrides it. Moving to another model is a one-line
change there, and existing abstracts are not regenerated; each document picks up
the new model the next time it is ingested or revised.

Undated model ids follow updates only within their own generation, so the
scheduled workflow
[`abstraction-model-drift.yml`](../../.github/workflows/abstraction-model-drift.yml)
runs `scripts.check_abstraction_model` daily. It fails when a Haiku newer than
the pin exists, or when the pin no longer resolves (the Models API reports no
retirement dates, so that is how a retired model shows). A failing run is the
prompt to bump the pin.

The check reads the Models API with a key held as the repository secret
`ANTHROPIC_MODELS_API_KEY`, dedicated to this read and separate from the
production abstraction key in Key Vault. Until that secret exists the run fails
rather than skipping.

## Deployment entry point

The authoritative deploy is **operator-triggered, per tenant, from committed
code**. From the repository's **Actions → infra → Run workflow**, select the
tenant's GitHub Environment and run it. The pipeline then, in order: builds and
pushes and scans both tenant images, runs what-if, verifies both receipts and applies the
Bicep, starts and waits on the in-VNet Postgres bootstrap job, converges the app
tier, and runs the post-deploy preflight. Re-triggering is the convergence
vehicle — every stage is idempotent — so a multi-pass bring-up is re-running the
workflow, not hand-running deploys.

The PR and push-to-`main` runs are **validate-only** (`az bicep build`); the
apply happens only on dispatch, gated behind the selected Environment's
`main`-only deployment-branch policy (per-tenant setup step 4).

A manual apply requires separate authorization. Record the operator, reason,
tenant, source SHA, run and attempt privately. Use a clean checkout and the
verified platform digests for that tenant from the same scan pair. A manual
apply skips the workflow gate. Record the bypass explicitly and never report it
as a passing scan. There is no routine exception for failed or missing scans.

Use this example only for the [initial apply](#initial-apply) of a new
tenant. For an existing tenant, including recovery, use the normal guarded
workflow with the current Environment and follow the [Postgres recovery
procedure](postgres-cloud-recovery.md) if a migration is in progress. Never
clear a generation or a migration fence to make a retry pass.

Use the same exported variables as the workflow deploy job, including the
deploy identity client ID, database administrator coordinates and seeded
SharePoint IDs. Explicitly set the generation to the empty string only for
a new tenant on its original database. Set `UPDATE_PGVECTOR_EXTENSION=false`.
Use the private temporary directory from the verification steps. Stop on a
failed guard, verify or apply. Keep other tenant operations paused throughout.

```bash
set -euo pipefail
: "${SHAREPOINT_SITE_ID:?}" "${SHAREPOINT_DRIVE_ID:?}" "${RUNNER_TEMP:?}"
test -z "$POSTGRES_GENERATION"
test "$UPDATE_PGVECTOR_EXTENSION" = false
bash deploy/postgres-migration-guard.sh deploy "$RESOURCE_GROUP_NAME" "$POSTGRES_GENERATION"
python3 deploy/release_images.py verify
az deployment sub create \
  --query properties.outputs --output json \
  --name "$ENVIRONMENT_NAME" \
  --location "$LOCATION" \
  --template-file infra/main.bicep \
  --parameters \
    environmentName="$ENVIRONMENT_NAME" \
    location="$LOCATION" \
    resourceGroupName="$RESOURCE_GROUP_NAME" \
    sageAudience="$SAGE_AUDIENCE" \
    publisherEmail="$PUBLISHER_EMAIL" \
    sageDigest="$SAGE_DIGEST" bffDigest="$BFF_DIGEST" \
    bffOidcClientId="$BFF_OIDC_CLIENT_ID" \
    mcpClientId="$MCP_CLIENT_ID" \
    deployClientId="$DEPLOY_CLIENT_ID" \
    baseDomain="$BASE_DOMAIN" \
    postgresGeneration="$POSTGRES_GENERATION" \
    postgresAadAdminObjectId="$POSTGRES_AAD_ADMIN_OBJECT_ID" \
    postgresAadAdminPrincipalName="$POSTGRES_AAD_ADMIN_PRINCIPAL_NAME" \
    sharepointSiteId="$SHAREPOINT_SITE_ID" \
    sharepointDriveId="$SHAREPOINT_DRIVE_ID" \
    updatePgvectorExtension="$UPDATE_PGVECTOR_EXTENSION" > "$RUNNER_TEMP/release-approval.json"
```

Subscription-scope deployments require a `--location` (it records the deployment
metadata; the resource group's own region is the `location` parameter). Keep the
`--location` flag in step with the `location` value.

## Per-tenant setup (one-time)

Run once per tenant by an operator with directory rights, before that tenant's
first deploy. Resolve the repository slug dynamically rather than hardcoding it,
and pick the Environment name you will deploy under:

```bash
REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner)"   # <OWNER>/<REPO>
ENVIRONMENT="<env>"             # the tenant's GitHub Environment name
SUBSCRIPTION_ID="<SUBSCRIPTION_ID>"
RESOURCE_GROUP_NAME="<resourceGroupName>"
LOCATION="<region>"             # the tenant's `location` deployment parameter
```

### 1. Create the Entra application

The CI deploy identity is a Microsoft Entra workload identity federated to this
repository's GitHub OIDC token — there is **no stored client secret**. It cannot
be created by the pipeline that needs it, so create it once by hand in the
tenant's directory:

```bash
APP_ID="$(az ad app create --display-name "cas-deploy-${ENVIRONMENT}" --query appId -o tsv)"
az ad sp create --id "$APP_ID"
```

### 2. Add the federated credential

One subject, for the environment-gated deploy, templated to the resolved slug and
the Environment name — never a literal owner/repo pair:

```bash
az ad app federated-credential create --id "$APP_ID" --parameters "{
  \"name\": \"github-environment-${ENVIRONMENT}\",
  \"issuer\": \"https://token.actions.githubusercontent.com\",
  \"subject\": \"repo:${REPO}:environment:${ENVIRONMENT}\",
  \"audiences\": [\"api://AzureADTokenExchange\"]
}"
```

The subject, shown as a placeholder, is `repo:<OWNER>/<REPO>:environment:<env>`.

Create the Environment and set its protection rules (step 4) before the first
deploy that uses this credential, and keep the two names identical. The
credential trusts whatever environment carries that name, and nothing here or in
the role script checks that the environment exists or is protected; the
scheduled environment check verifies the protections of every environment that
does exist. Order matters because GitHub creates a missing environment, with no
protection rules, the first time a job names it; one created that way stays
unprotected until the next scheduled check reports it.

Add **no other subject** — no `ref:` (branch or tag) and no `pull_request`
subject. Only an environment subject puts the token behind the Environment's
protection rules (step 4); a branch subject would let a run that never binds the
Environment sign in as the deploy identity. The role script in step 3 refuses
to run while the application carries any other subject, and its `--show` mode
prints the subjects for the record.

### 3. Assign the deployment roles

The deploy identity creates the resources in the tenant's resource group —
**and** the role assignments those resources carry (the Key Vault module grants
the SAGE and CAS BFF managed identities data-plane read on the vault, the
container-app and bootstrap modules grant `AcrPull`, and the API Management
module grants `Monitoring Metrics Publisher`) **and** the relational store's
`CanNotDelete` lock. `Contributor` creates resources but excludes
`Microsoft.Authorization/*/Write` wholesale, so the role assignments and the
lock each need a grant of their own, or the deploy fails with
`AuthorizationFailed` on the first module that assigns a role or declares a lock.

[`deploy/bootstrap/deploy-identity-roles.sh`](../../deploy/bootstrap/deploy-identity-roles.sh)
grants exactly that, and nothing at subscription scope beyond what a
subscription-scope deployment needs:

| Role | Scope | Why |
|---|---|---|
| `CAS deployment orchestrator (<subscription>)` (custom: read, write, delete, validate and what-if on `Microsoft.Resources/deployments`, and their operation reads) | subscription | `main.bicep` deploys at subscription scope; every resource the deployment touches is still authorized against the grants below |
| `Contributor` | resource group | the resources themselves, the resource-group update, and the Log Analytics query reads the maintenance diagnostics and the deploy's pgvector version report use |
| `Role Based Access Control Administrator`, conditioned | resource group | the templates' own role assignments: the condition admits only the role definitions the templates assign, granted to service principals |
| `CAS deployment lock operator (<subscription>)` (custom: read, write and delete on `Microsoft.Authorization/locks`) | resource group | the relational store's delete lock |

The identity can therefore neither create resource groups nor change any
resource outside its own, and cannot grant itself or anyone else a role the
templates do not assign. One reach remains at subscription scope: on a shared
subscription it can read, and delete the records of, other subscription-scope
deployments. It cannot cancel one, and a deployment record is history, not a
resource. The custom role names carry the subscription id because role names are
unique per directory.

The script also does what the identity no longer may, under your rights: it
registers every resource provider the templates use (a subscription that has
never used one would otherwise fail the first deploy with
`MissingSubscriptionRegistration`) and creates the resource group when it is
absent. A custom role that already exists is checked against the expected
actions, and the run stops if one was widened by hand. A module that starts
assigning a new role, or deploying a resource from a new provider, must add it
to the script's `ASSIGNABLE_ROLES` or `RESOURCE_PROVIDERS`;
`tests/deploy/test_deploy_identity_roles.py` fails until it does, and the
script replaces the conditioned assignment on its next run.

```bash
APP_ID="$APP_ID" SUBSCRIPTION_ID="$SUBSCRIPTION_ID" \
  RESOURCE_GROUP_NAME="$RESOURCE_GROUP_NAME" LOCATION="$LOCATION" \
  deploy/bootstrap/deploy-identity-roles.sh
```

The script is idempotent. A newly created custom role can take a minute to
propagate; if an assignment fails on a role it has just created, re-run it.

**Moving an existing tenant to this grant.** A tenant bootstrapped before this
grant holds `Contributor` and `User Access Administrator` at subscription scope,
or one of the alternatives earlier versions of this runbook offered: `Owner`, the
same pair at the resource group, or `AcrPush` on the registry. Run the script,
dispatch a deploy and let it pass the preflight with both sets in place, then
remove everything outside the narrowed set and deploy once more to show the
narrowed set suffices on its own:

```bash
APP_ID="$APP_ID" SUBSCRIPTION_ID="$SUBSCRIPTION_ID" \
  RESOURCE_GROUP_NAME="$RESOURCE_GROUP_NAME" \
  deploy/bootstrap/deploy-identity-roles.sh --remove-legacy
```

`--remove-legacy` refuses unless all four narrowed assignments are in place,
the conditioned one with its current condition, and then removes every other
assignment the identity holds in the subscription. An assignment inherited from a
management group above it is reported and fails the run instead, since it has to
be removed at its own scope. Record the result with `--show`,
which lists the identity's federated credentials and assignments and exits
non-zero on any listed assignment outside the narrowed set, inherited ones
included. Azure's role-assignment listing is eventually consistent, so the script
reads it again while part of the narrowed set is missing; a listing that omits
only an assignment outside the set cannot be detected, so if a pass follows a
change made moments earlier, run `--show` again a minute later. Every read names the subscription, so it does not matter which
subscription your CLI session currently points at.

Azure may store a condition in a normalized form. If it does, three things
follow, all failing closed: a re-run replaces the conditioned assignment every
time, `--remove-legacy` refuses because it cannot find the assignment with the
expected condition, and `--show` reports that assignment as outside the
narrowed set. Compare the stored condition with the one the script builds. The
replacement deletes and then re-creates the assignment, so an interrupted run
leaves the identity unable to assign roles until the next run.

### 4. Create the Environment and set its variables

In the repository's **Settings → Environments**, create an environment named
`${ENVIRONMENT}`; its name must match the federated subject from step 2. Every
job that signs in to Azure binds this environment, so its protection rules are
the gate on the deploy identity. Set:

- **Deployment branches:** *Selected branches and tags*, with the single branch
  rule `main`. Not *Protected branches only*, which admits any branch a ruleset
  protects. This is what keeps code on any other branch from the credential.
- **Allow administrators to bypass configured protection rules:** off, so an
  administrator cannot push a run past any protection rule added later, such as
  a wait timer, a reviewer or a custom rule.
- **No required reviewer.** A reviewer cannot stop a caller that holds the
  owner's credentials, which can approve a pending deployment through the API,
  and `main` already requires a pull request; it would only stall every run on a
  manual approval. Adding one is harmless: the check neither requires nor
  refuses it. The maintenance workflow's destructive commands carry their own
  retyped confirmation. This rests on there being one actor, the repository
  owner, whose credentials every agent uses, and on `main` requiring a pull
  request with no approvals. If another person gains write access, or `main`
  starts requiring an approving review, revisit it: a reviewer then becomes a
  second party rather than a click.

The [`ruleset-drift`](../../.github/workflows/ruleset-drift.yml) workflow checks
these on a schedule for every environment in the repository and fails when the
`main`-only branch policy is missing or administrator bypass is on. An
environment nothing uses is either protected the same way or deleted.

Then set the tenant's parameter set as **environment-scoped variables** (not
secrets — these are non-sensitive identifiers — and not repository-wide, so each
tenant's set is isolated). The deploy identity and the Bicep parameters all live
here:

```bash
TENANT_ID="$(az account show --query tenantId -o tsv)"
gh variable set AZURE_CLIENT_ID       --env "$ENVIRONMENT" --body "$APP_ID"
gh variable set AZURE_TENANT_ID       --env "$ENVIRONMENT" --body "$TENANT_ID"
gh variable set AZURE_SUBSCRIPTION_ID --env "$ENVIRONMENT" --body "$SUBSCRIPTION_ID"

# Bicep parameter set (one value per tenant coordinate):
gh variable set ENVIRONMENT_NAME      --env "$ENVIRONMENT" --body "<environmentName>"
gh variable set LOCATION              --env "$ENVIRONMENT" --body "<region>"
gh variable set RESOURCE_GROUP_NAME   --env "$ENVIRONMENT" --body "<resourceGroupName>"
gh variable set SAGE_AUDIENCE         --env "$ENVIRONMENT" --body "<api://sage-app-id>"
gh variable set PUBLISHER_EMAIL       --env "$ENVIRONMENT" --body "<ops@example.org>"
gh variable set BFF_OIDC_CLIENT_ID    --env "$ENVIRONMENT" --body "<bff-client-id>"
gh variable set BASE_DOMAIN           --env "$ENVIRONMENT" --body "<example.org>"
# Optional coordinates (set once the bootstrap scripts emit them):
gh variable set POSTGRES_AAD_ADMIN_OBJECT_ID      --env "$ENVIRONMENT" --body "<object-id>"
gh variable set POSTGRES_AAD_ADMIN_PRINCIPAL_NAME --env "$ENVIRONMENT" --body "<principal-name>"
gh variable set SHAREPOINT_SITE_ID    --env "$ENVIRONMENT" --body "<site-id>"
gh variable set SHAREPOINT_DRIVE_ID   --env "$ENVIRONMENT" --body "<drive-id>"
# Preflight expectations. The list names every vault the deploy gate requires
# discovery to have loaded, and the gate fails closed on a missing one. Name only
# vaults this tenant actually has: at bring-up that is exactly `cloud_validation`,
# the one vault seed-vault-source.sh creates. Vaults added later through the
# maintenance surface can be appended once they exist; a vault that only exists in
# a local development environment must never appear here, because the gate would
# then fail closed on every deploy forever. Separate appended ids with a bare
# comma and no spaces -- the gate splits on the comma alone, so a leading space
# becomes part of the id and the vault reads as missing.
# Set this only after the validation vault's config has actually been seeded into
# the document library (sharepoint-vault-source.md §4). Knowing the SHAREPOINT_*
# coordinates above is a weaker condition and does not imply it: the bootstrap
# script seeds before emitting them, but the manual runbook resolves them three
# steps earlier, at §1.
gh variable set PREFLIGHT_EXPECTED_VAULTS --env "$ENVIRONMENT" --body "cloud_validation"
gh variable set PREFLIGHT_VAULT_SOURCE    --env "$ENVIRONMENT" --body "document_store"
# Optional. Days before the wildcard certificate's expiry at which the
# preflight's wildcard_tls_expiry check fails the deploy; unset means 30.
# gh variable set PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS --env "$ENVIRONMENT" --body "30"
```

Complete the role grants, [registry setup](#first-registry) and tenant
variables before dispatch. Follow the [initial apply](#initial-apply) sequence
for a new tenant.

### 5. Grant the deploy identity read on SAGE

The post-deploy preflight authenticates to SAGE *as the deploy identity*: it mints
a v2 `.default` token for the SAGE audience and reads `/sage_vaults` to prove the
backend is reachable. That token clears the APIM edge on issuer and audience
alone, but the SAGE backend additionally requires the token to carry a configured
role or scope. A service principal acquires no delegated scope, so the deploy
identity must hold an **application role** on the SAGE resource server. The
SAGE resource requires app-role assignment (the access-group gate in the
[Entra bootstrap](entra-app-registrations.md)), so without this grant Entra
refuses the deploy identity's `.default` mint outright and the preflight cannot
obtain a token at all.

Grant the **read-only `Sage.Reader`** application role — the minimal role the
preflight read needs. This is **least-privilege**: `Sage.Reader` confers read
across the SAGE surfaces and nothing more; the deploy identity is **not** made an
owner of the SAGE registration and is granted no write or admin role. Run this
after the [Entra app-registrations bootstrap](entra-app-registrations.md)
([Stage 0](cloud-deploy-stages.md)) has created the SAGE resource server, whose
service principal owns the role. In this shell, first initialize the application
names using the [environment-selection block](entra-app-registrations.md#environment-selection)
with the same `ENTRA_APP_SUFFIX` used for that environment’s bootstrap. The
provisioning group remains independently selected; its membership does not grant
the deploy identity this application role.

```bash
SAGE_APP_ID="$(az ad app list --filter "displayName eq '${SAGE_APP_NAME}'" \
  --query '[].appId' -o tsv)"
SAGE_SP_ID="$(az ad sp list --filter "appId eq '${SAGE_APP_ID}'" --query '[0].id' -o tsv)"
SAGE_READER_ROLE_ID="$(az ad sp show --id "${SAGE_SP_ID}" \
  --query "appRoles[?value=='Sage.Reader'].id | [0]" -o tsv)"
DEPLOY_SP_ID="$(az ad sp list --filter "appId eq '${APP_ID}'" --query '[0].id' -o tsv)"

EXISTING="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" \
  --query "value[?principalId=='${DEPLOY_SP_ID}' && appRoleId=='${SAGE_READER_ROLE_ID}'].id" \
  -o tsv)"
if [ -z "$EXISTING" ]; then
  az rest --method POST \
    --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${DEPLOY_SP_ID}/appRoleAssignments" \
    --body "{\"principalId\":\"${DEPLOY_SP_ID}\",\"resourceId\":\"${SAGE_SP_ID}\",\"appRoleId\":\"${SAGE_READER_ROLE_ID}\"}"
fi
```

The grant is idempotent — the lookup finds a pre-existing assignment and skips
the POST — so a re-provision or a fresh-tenant bring-up reaches the same state
without a manual hand-grant, and a failed POST surfaces instead of being
discarded. `SAGE_APP_ID` is found by exact display name; check that it resolved
to one value.

## Container images and the ACR push

The [`CI`](../../.github/workflows/ci.yml) workflow builds the SAGE and CAS BFF
images and runs the container smoke tests on every push to `main` and
merge-group entry, and on a pull request when the image recipe or the embedding
trial's surface changes (see [branch protection](branch_protection.md)), via the
shared reusable [`build-images`](../../.github/workflows/build-images.yml)
workflow with the push **disabled** — CI is the regression gate, not a publisher.
A pull request that changes only application source skips that build; the `main`
push builds and smokes the merged tree before any deploy can take it. The layer
cache is written by the deploy arm and by the daily
[`image-cache`](../../.github/workflows/image-cache.yml) build of `main`, not by
CI runs, which only read it.
The push to a registry happens in the deploy pipeline, because each tenant has
its own Azure Container Registry: the `infra` workflow's `build` job calls the
same reusable workflow with the push **enabled** and the tenant's Environment, so
the artifact it provisions is built from the committed commit and lands in that
tenant's registry.

**The smoke tests run on the CI arm only.** The deploy arm builds and pushes
without re-running them, and two facts are what entitle it to. A deploy
dispatches `origin/main` HEAD and refuses a commit whose own CI run is not
green, so the commit it ships has already been through the arm that smokes —
though note that rule lives in the operator tooling, not in this repository, and
any `workflow_dispatch` reaches the build with the push on. And every base image
both Dockerfiles resolve is digest-pinned, so a rebuild of that commit starts
from the same bases and the same locked dependency sets rather than merely from
the same recipe.

Be precise about how far that second fact reaches, because it is easy to
overstate. It is not byte-equality: the SAGE runtime stage installs its apt
packages from moving indexes, so that layer is identical across the CI build and
the deploy build only while the layer cache still serves it — and is rebuilt,
possibly differently, once it does not. The build also keys that layer to the
UTC date (the `APT_REFRESH` build arg), so the cache serves it only to builds on
the same day: a deploy on a later day than its commit's `main` run re-resolves
it even when every cache entry survives, picking up whatever Debian security
fixes have been published since. The embedder weights come from a pinned model
revision, and the implementation comes from the locked Transformers package.
The cache preserves the apt layer while it survives on the same UTC day.

Which makes it worth knowing who fills that cache. It is written from two places
only — the daily `image-cache` build of `main`, and the deploy dispatch itself —
because those write the scope every other run reads, and once a day is enough to
keep it warm. CI runs, on pull requests and on `main` alike, read that scope and
never write to it, so a branch cannot warm the cache a deploy will use. A deploy
reuses the apt layer only when that day's `image-cache` build or an earlier
same-day deploy produced it, and otherwise rebuilds it. The repository's Actions
cache is capped at 10 GB and evicts least-recently-used entries without
reporting it; writing from every `main` push filled it and evicted the
dependency layers every build relies on.

The CI smoke result describes a build of the source revision. The deployment
job checks the actual pushed bytes separately. BuildKit reports each root
digest. The job checks the release tag against that root and selects its
Linux amd64 manifest, excluding attestations. Trivy scans the digest reference
with the same pinned binary, OS package selection, HIGH/CRITICAL threshold,
fix availability and expiring exceptions as CI. A scanner error fails the gate.
Immediately before apply the job resolves both tags again and validates both
receipts against the workflow SHA, run, attempt, service, registry, platform,
digests and scanner policy. Tags remain discovery aids. Both applications,
bootstrap and maintenance pull by digest even if a tag later moves.

### First registry

After creating the resource group, deploy only the registry module for a new
tenant. Use the same subscription, group and region as the deployment. This
creates no app or job. Existing tenants with their registry configured skip it.

```bash
ACR_LOGIN_SERVER="$(az deployment group create --name tenant-registry --resource-group "$RESOURCE_GROUP_NAME" \
  --template-file infra/modules/registry.bicep --parameters location="$LOCATION" \
  --query properties.outputs.acrLoginServer.value -o tsv)"
test -n "$ACR_LOGIN_SERVER" && gh variable set ACR_LOGIN_SERVER --env "$ENVIRONMENT" --body "$ACR_LOGIN_SERVER"
```

### Private release evidence

The tenant registry must disallow anonymous pulls. Its access and retention
policy applies to the scratch images in `cas-release-evidence`. Each contains
only `/receipts.json`. The tags are `RUN_ID-ATTEMPT-scan` and
`RUN_ID-ATTEMPT-serving`. The latter adds the original apply approval, active revision and configured
digest reference for each service. After a successful apply, observation runs
even if bootstrap, convergence or preflight fails, unless the job is canceled.
It cannot clear an earlier failure or release the migration fence on failure.
Missing approval or readback data leaves the affected service pending. If the
job is canceled or evidence cannot be pushed, treat the missing pair as pending. An unexpected revision, image or traffic split fails verification.
This checks the active revision configuration, not a hash computed inside a replica.

For an authorized read-only recheck, use the workflow's checkout and a private
temporary directory. Set `ACR`, `ENVIRONMENT_NAME`, `RESOURCE_GROUP_NAME`,
`GITHUB_SHA`, `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT` from the target run.
Authenticate Docker to that registry. Extract the serving pair without running
the image, then compare it with the current Azure revisions.

```bash
set -euo pipefail
export RUNNER_TEMP="$(mktemp -d)"
ref="$ACR/cas-release-evidence:$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT-serving"
docker pull "$ref"
cid="$(docker create "$ref" /unused)"
docker cp "$cid:/receipts.json" "$RUNNER_TEMP/release-receipts.json"
docker rm "$cid" >/dev/null
python3 deploy/release_images.py check
```

Keep the extracted file private. Do not publish raw reports or credentials.
A missing scan pair, stale attempt or failed scan requires a new successful
workflow run. For a mismatch, hold further rollout and reconcile both revisions
with the approved deployment. A read failure remains pending until verified.
Only a new authorized deployment writes new serving evidence.

### Initial apply

**Check DNS ownership before first binding.** The template requests the BFF
custom domain with SNI enabled during the first full apply. [Microsoft’s
custom domain procedure](https://learn.microsoft.com/en-us/azure/container-apps/custom-domains-certificates)
verifies DNS before binding. Confirm whether the tenant can complete that
binding on creation. Include the initial hostname binding and its DNS
validation in fresh-tenant acceptance. A successful image scan does not
establish domain ownership.

If validation requires the app to exist first, stop the full apply path.
Arrange a separately authorized staged deployment of the BFF without the
custom hostname. The current full template has no switch for that stage.
Read the app's ingress FQDN and custom domain verification ID directly from
Azure, publish the CNAME for `cas` and TXT for `asuid.cas` in the tenant zone,
and verify both before binding. Do not rely on subscription outputs from a
failed apply. Recheck the scan pair and migration guard before retrying.

Before the first full apply, create the identities and vault **without**
deploying apps. The custom-domain module imports the wildcard certificate
even when secret grants are disabled. Use the same tenant subscription,
resource group, environment name, region and tags as the full deployment.
Run the following in Bash after registry setup, only for an authorized new tenant.

```bash
set -euo pipefail
tags="$(jq -cn --arg env "$ENVIRONMENT_NAME" '{project:"CAS",environment:$env,managedBy:"bicep"}')"
ids="$(az deployment group create --resource-group "$RESOURCE_GROUP_NAME" --name identity \
  --template-file infra/modules/identity.bicep --parameters location="$LOCATION" \
  environmentName="$ENVIRONMENT_NAME" tags="$tags" --query properties.outputs -o json)"
vault_args=(--resource-group "$RESOURCE_GROUP_NAME" --name keyvault
  --template-file infra/modules/keyvault.bicep --parameters location="$LOCATION" tags="$tags")
for role in sage bff apim; do
  principal="$(jq -er --arg role "$role" '.[$role+"IdentityPrincipalId"].value | strings | select(length>0)' <<<"$ids")"
  vault_args+=("${role}PrincipalId=$principal")
done
KEY_VAULT_NAME="$(az deployment group create "${vault_args[@]}" keyVaultSecretsLoaded=false \
  --query properties.outputs.keyVaultName.value -o tsv)"
test -n "$KEY_VAULT_NAME"
export KEY_VAULT_NAME
```

Use this group output for `KV` in the [secret loading guide](key-vault-secrets.md)
instead of querying subscription outputs. Obtain the operator roles there,
supply the loader inputs privately, then run the following in the same shell.

```bash
bash deploy/bootstrap/load-key-vault-secrets.sh
az deployment group create "${vault_args[@]}" keyVaultSecretsLoaded=true --output none
```

Verify the secrets and certificate and allow the grants to propagate before
import. Seed the [vault source](cloud-deploy-stages.md#stage-2--seed-secrets-and-vault-source)
using the identity `id-sage-${ENVIRONMENT_NAME}`. Carry the emitted site and
drive IDs into the deployment. Stop on any failed preparation step.

For the separately authorized first apply, follow the extraction steps above
using the preparation run's `-scan` suffix instead of `-serving`. Omit the
`check` command because this run has no serving revisions. Set the run
coordinates from GitHub, confirm the checkout matches the run SHA and use
the tenant registry for both Azure CLI and Docker authentication. The gate
requires a successful `foundation` or `tenant-registry` deployment with a matching
registry output. Conflicting hosts block verification. If foundation failed before
returning a host, the successful standalone deployment can establish the target.

```bash
set -euo pipefail
test "$(git rev-parse HEAD)" = "$GITHUB_SHA"
pair="$RUNNER_TEMP/release-receipts.json"
export IMAGE_TAG SAGE_ROOT BFF_ROOT SAGE_DIGEST BFF_DIGEST
IMAGE_TAG="$(jq -er '.[0].tag' "$pair")"
SAGE_ROOT="$(jq -er '.[0].root' "$pair")"
BFF_ROOT="$(jq -er '.[1].root' "$pair")"
SAGE_DIGEST="$(jq -er '.[0].digest' "$pair")"
BFF_DIGEST="$(jq -er '.[1].digest' "$pair")"
python3 deploy/release_images.py verify
```

Only after success, use the verified digests in the authorized manual apply
above with secret grants enabled (the default). Dispatch the normal workflow
for bootstrap, convergence, preflight and serving evidence. Preparation alone
never verifies a rollout.

### Push authorization

The registry's admin user is disabled by design (see
[`infra/modules/registry.bicep`](../../infra/modules/registry.bicep)), so
the push authenticates via the OIDC deploy identity rather than a stored
credential — `az acr login` exchanges the workload-identity token for a registry
token. The resource-group `Contributor` role assigned in the bootstrap (§3)
covers push to the registry in that group, so the push works as soon as the
variable above is set.


## Image-based recovery

The `infra` workflow always runs the deployment logic on protected `main`.
Recover a previously successful **forward** deployment of the same GitHub
Environment using its workflow run ID and exact attempt. The workflow verifies
both images against the successful tenant deployment job, the private scan and
serving receipts produced during that attempt, the registry's immutable
`linux/amd64` manifests and the matching Azure revision templates created
during apply. If an artifact, historical revision or successful Environment
status is missing, the selection is refused.

Prepare and scan the recovery pair before the rollout window. To try the original
pair, omit `rebuild_recovery` from this command. Set it only for a production
revision with a reviewed patch in the protected workflow.

```sh
gh workflow run infra.yml --ref main -f environment="$environment" \
  -f prepare_images_only=true -f recovery_run="$source_run" \
  -f recovery_attempt="$source_attempt" -f rebuild_recovery=true
```

The patched preparation builds an archive of the verified source with the
reviewed Debian package update applied to the two historical recipes. It
executes neither historical workflow files nor host scripts from that source.
Registry tags identify output from one preparation attempt; later jobs
corroborate the recorded pair against the exact successful preparation job
and resolve the immutable manifests directly. Retain the preparation run ID,
attempt and private evidence. Preparations expire after seven days. Keep
receipts, registry credentials and application configuration in the private
tenant evidence store.

A canceled workflow can leave an Azure job running. Before preparing vault
data for rollback, check the tenant's maintenance and bootstrap execution
histories. Wait for any running execution to finish and reconcile its effects.
Keep the write freeze if the outcome is unknown. Both rollback and landing
refuse active or unverified job state.

Dispatch rollback only after the operator verifies data compatibility and
authorizes the rollout. Omit `recovery_preparation` to scan and roll out the
original pair directly when that pair passes current policy. Use the
preparation reference for a patched pair.

```sh
gh workflow run infra.yml --ref main -f environment="$environment" \
  -f recovery_run="$source_run" -f recovery_attempt="$source_attempt" \
  -f recovery_preparation="$preparation_run-$preparation_attempt"
```

The rollout rechecks the pair using current scan policy before Bicep apply.
The what-if gate rejects database changes. The workflow preserves the
already-serving database generation and migration fence, updates the
bootstrap and maintenance job image references, and skips bootstrap
execution, conversion and extension updates on rollback. Check preflight and
the serving receipts, then verify legacy configuration discovery, reads and
traversal for each vault. If conversion started, reconcile the conversion
report and the current database before resuming forward deployment. An image
change leaves committed conversions and subsequent source and database writes
in place. The normal forward dispatch omits all recovery inputs.

Before enabling legacy conversion, require a successful preparation of the
named historical deployment. Supply its source run, source attempt and
preparation run-attempt alongside the conversion inputs. The workflow
requires successful exact-main CI, independently rescans the recovery pair,
then scans the forward pair. Any failed eligibility check stops before apply.


## Legacy vault conversion at landing

The CAS-ADR-063 landing build reads vault declarations from Postgres. Merging it
to `main` only runs infrastructure validation. To deploy it, dispatch `infra`
from `main` for the tenant Environment with `convert_legacy_vaults=true`.
`convert_first_vaults` optionally supplies a comma-separated list in conversion
order. Other vaults follow in vault-id order. Keep `POSTGRES_GENERATION` at its
current value throughout this deploy.

1. The workflow builds and scans the landing images, applies Bicep with the
   approved digests, and waits for the in-VNet Postgres bootstrap job.
2. It renews the Azure sign-in and waits up to five minutes for the approved
   SAGE revision to be the sole active revision. It then updates the maintenance
   job's conversion request and starts one execution with retries disabled.
3. The job dry-runs every vault. If all pass, it applies each conversion in its
   own transaction and compares sampled traversals after that vault commits.
   A schema with neither a legacy declaration nor a stored configuration table
   gets one report with its document count and a summary of
   `skipped: no configuration`. The job leaves it untouched and continues.
   If it skips any such schema and finds no legacy declarations at all, it
   fails before applying any changes. Check the vault root and its binding.
4. After a successful conversion job, convergence restarts the approved SAGE
   revision so startup loads the committed vault declarations. Preflight
   verifies that at least one vault loaded and that the tenant's
   [configured expected vaults](#4-create-the-environment-and-set-its-variables)
   are served. The job's result gates every vault it attempts. Read the summary
   for skipped schema ids, which the job does not gate. The workflow then checks
   serving revisions and releases the migration fence, when applicable.
5. The deploy logs show a best-effort console excerpt and retrieve the full
   conversion execution report from Log Analytics after preflight. On a
   failed conversion, the report step still runs if the workflow was not
   cancelled. Log ingestion can lag.

### Landing failures and recovery

- **Eligibility refuses before apply.** Read the failing condition and retain
  the private evidence for both pairs. The running images and vault data
  remain as they were. Resolve the refusal before dispatching again.
- **Conversion input omitted.** The new build starts with no legacy vaults
  loaded. Preflight fails on zero vaults. Dispatch again with the input enabled.
- **The offline guard refuses.** No conversion request was sent to the
  maintenance job. Investigate why the approved revision did not become the
  sole active revision before dispatching again.
- **Phase 1 refuses.** Every dry-run report is printed and no vault changes.
  Convergence, preflight and fence release are skipped. The landing service
  serves no vault. To restore service, dispatch the prepared previous images
  using [image-based recovery](#image-based-recovery).
- **A schema was skipped.** Neither build serves it. If the job otherwise
  succeeded, the other vaults are already converted. For an expected vault,
  restore its missing legacy declaration to its folder. Dispatch `infra`
  again with conversion enabled or run the single-vault conversion. Already
  converted vaults are skipped. For a leftover schema, use `delete_vault`.
- **Deleting an unconverted hosted vault.** On the landing build,
  `delete_vault` removes its folder and legacy declaration along with the schema.
- **Phase 2 fails or reaches the one-hour execution ceiling.** Earlier vaults
  stay converted and later vaults stay untouched. A failure before commit
  rolls back the transaction (`apply failed`). If the summary says
  `converted, not compared: failed after the commit`, the vault is converted.
  Check it by hand before relying on it. A later run skips the converted
  vault without comparing it. An unexpected traversal difference stops
  the run after the affected vault has committed. Its report lists the difference. Explain that
  difference before dispatching again. A later run reports this vault as already
  converted and skips it without repeating the comparison. Fix the cause and
  dispatch again with conversion enabled, or follow the checks below before
  dispatching the prepared previous images. Conversion is additive and
  leaves legacy config files in place. Recovery does not restore data.
- **Preflight reports zero vaults after a successful conversion.** It may
  have reached a replica that started before the conversion. Run [preflight
  by hand](#post-deploy-preflight-gate) to verify the restarted service before
  deciding on recovery. A zero count alone does not establish a conversion
  failure.

The conversion request stays on the maintenance job until a deploy resets the
template or a single-vault conversion dispatch overwrites the request. Both workflows share the tenant concurrency group.
Conversion and maintenance dispatch cannot overlap for that tenant.

### Single-vault conversion and rollback preparation

Use the `maintenance` workflow on `main` with command `convert_vault` and
the vault id. By default it dry-runs. Set `apply=true` and retype the vault id
in `confirm` to apply. Put any optional edge names to define in `target`,
separated by spaces. The workflow surfaces the full execution report on success
and failure. A later run skips an already converted vault without repeating
the comparison, unless `target` names an optional edge type (`covers`,
`bundles_with` or `instantiated_from`). As a dry run, that run reports the
definition it would add and compares nothing. Applied, it adds each named
definition the vault lacks and samples traversals again. Both sides of that
comparison are read after the conversion, so it does not replace the original
report.
Explain an unexpected traversal difference in the original report before
dispatching either workflow again.

The workflow does not reload or restart the serving revision. For a vault the
revision already serves, a definition added this way is not picked up until
the vault is reloaded. Until then `list_edge_types` lists the new type as
writable, writes of it are refused with `undeclared_edge_type`, and the
built-in `covers` suggestion stays off without a warning. `get_vault_config`
does not list the new type, and an `edge_type_registry` update built from
that read removes the definition without a warning. After the workflow
succeeds, call `reload_vault` for that vault before any other change to its
configuration. It is on the maintenance surface (`/mcp_maint`, or
`POST /sage_vaults/{vault_id}/maintenance/reload`). Reload when no ingest is
in flight for that vault: abstraction in flight settles at
`abstraction_interrupted` and is not run again until the next restart. A
restart of the revision has the same effect as the reload. A vault the
revision is not serving, such as one converted after the revision started, is
loaded only by a restart. `reload_vault` answers `vault_not_found` for it.
Restart the active revision with `az containerapp revision restart`.

Until you give up rollback, do not declare a new edge type, declare an
optional built-in type with a resolution policy other than `transitive_both`,
retire an optional built-in type or create a vault.

The previous build reads only these edge type names: `supersedes`,
`derived_from`, `instantiated_from`, `covers`, `references`, `bundles_with`,
`authoritative_for`, `depends_on`, `sync_target`, `retracts` and `merged_from`.
Before rollback, while the landing build still serves, check each vault in
`list_vaults` for any other name:

1. Read `get_vault_stats` (`GET /sage_vaults/{vault_id}/stats`). Every key of
   `by_edge_type` outside that list is a name with stored edges, and its value
   is their count.
2. Read `list_staging_edges` and note every item whose `edge_type` is outside
   that list.

Do not use `list_edge_types` for this check. It returns no counts, and its
`auxiliary` origin also marks `covers`, `bundles_with` and `instantiated_from`,
which the previous build reads. `get_vault_stats`, `get_vault_config` and
`update_vault_config` are on the maintenance surface (`/mcp_maint`). The other
tools named here are on `/mcp`.

For each name found, either do not roll back or remove it in this order:

1. Read `get_vault_config`. With `update_vault_config`, send back the complete
   `edge_inference` section without any `tier_assignments` entry whose
   `edge_type` is the name, and the complete `lifecycle` section with
   `creates_edge` set to null on any transition that names it. Each section is
   replaced whole. An inference rule that still names the type writes or
   stages it again at a later ingest or `recompute_pipeline`, and any
   reference that remains blocks step 4.
2. List its edges with `search` (`target: "edges"`,
   `filters: {"edge_type": "<name>"}`, `limit: 100`; the default is 10). Remove
   each with `delete_edge` and repeat until `total_available` is 0.
3. Dismiss each of its staged candidates. Pass the item's `id` from
   `list_staging_edges` to `update_staging_edge` as `edge_id`, with
   `action: "dismiss"`. Do not confirm them.
4. Read `edge_type_registry.entries` from `get_vault_config` and send the list
   back with `update_vault_config`, less the entry for the name. If
   `list_edge_types` shows an `auxiliary` type that this read lacks, call
   `reload_vault` first. The update replaces the whole list, so keep every
   other entry, including `covers`, `bundles_with` and `instantiated_from`
   where present. An entry left out is removed without a warning when nothing
   uses it. The server refuses with `edge_type_in_use` while any edge, staged
   candidate or configuration reference of the name remains. Once the update
   succeeds, no new row of that name can be stored.

Apply steps 1 and 4 to every other vault-declared name as well, even one with
no rows yet. Those are the `edge_type_registry.entries` entries other than
`covers`, `bundles_with` and `instantiated_from`. The landing build accepts
writes until the previous build takes over, and a row stored after the check
has the same effect as one found by it.

If any step cannot be completed, do not roll back. Nothing can be cleaned up
afterwards without landing again.

On the previous build, an edge whose name is outside that list fails any edge
search page that contains it and cannot be deleted. A single staged candidate
with such a name fails the entire staged-edge list and cannot be dismissed or
confirmed. Traversals omit those edges, with a warning only in the server
log. Vaults created on the landing build have no legacy configuration and are
invisible to the previous build.

If a vault retired an optional built-in type, the new trigger rejects the
previous build's writes of that type, edges and staged candidates alike. If a
vault declares an optional built-in type with a resolution policy other than
`transitive_both`, a foreign key rejects the previous build's edge writes of
that type, because the previous build always writes that policy. A rejected
edge write reaches the caller as an internal error (HTTP 500 over REST). The
database message is in the server log. `list_edge_types` shows each type's
`resolution_policy` and `writable` state. Before rollback, send a retired
optional type's entry back with `writable: true`.

Even if you have used none of these new features, these limits remain:

- It cannot write optional edge types missing from the vault's definitions.
  Define the needed types via the single-vault maintenance workflow before
  deploying the previous images. Run this maintenance operation while the
  landing image still serves.
- Its staged-edge confirmation writes without a resolution policy, so the
  converted schema rejects the write. Leave staged edges unconfirmed while
  running the previous build.
- Its batch ingest, with edge inference on (the default), stages a `covers`
  candidate for a workflow file and a content file that share a filename code
  when at least one of the two is in the batch. In a vault that does not
  define `covers`, or that retired it, the converted schema rejects each
  candidate. The files are still ingested, and the batch reports an
  `edge_creation_failed` warning for each candidate.
- It reads the legacy config. Read any changes made since landing via
  `get_vault_config` before rollback and reapply them to the legacy config
  as needed.
- A second landing does not read the legacy config of a vault that is already
  converted. Configuration changes made under the previous build are not
  carried forward. Reapply them with `update_vault_config` after landing again.

After preparing for those limits, dispatch the verified previous images. Check
legacy configuration discovery, reads and traversal before resuming normal
traffic. Reconcile converted and unconverted vaults before dispatching the
forward images again.

## Post-deploy preflight gate

Every deploy is gated by an automated preflight (CAS-ADR-042): after the stack
is applied, [`deploy/cloud-preflight.sh`](../../deploy/cloud-preflight.sh) probes
the live tenant and checks **every layer independently** — edge routing
(unauthenticated OAuth discovery `200`, unauthenticated `/mcp` `401`, an
authenticated request reaching the backend), SAGE liveness and vault-load count,
Postgres-backed retrieval, a read-only sweep across the Core API router groups
(vault-scoped reads, document reads, and the pure-computation filename parser),
Key Vault secret resolution, the wildcard certificate's served expiry on both
custom hostnames (failing within `PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS`, default 30),
provider-agnostic DNS resolution, and SharePoint vault-source reachability —
emitting a single pass/fail matrix that names every
failing layer. It also verifies that every OAuth resource identity the edge
advertises is registered in the directory, by minting a token scoped to each
advertised resource (CI arms this via `PREFLIGHT_RESOURCE_TOKEN_PROBE_CMD`; a
hand run without it SKIPs the check) — the one gap that otherwise surfaces only
as a browser-context client dead-ending at `/authorize` with `invalid_target`. Each check carries an
anti-coincidental control (a `401`, for instance, is credited only when the
discovery-`200` control proves the edge is genuinely live, not a blanket edge
failure that makes everything look "as predicted"). It **reports; it never
fixes** — a verification artifact, not a deploy step.

The deploy pipeline runs it as the final stage, minting the bearer token from the
deploy identity. It signs in to Azure again immediately before the preflight: the
federated sign-in's client assertion is accepted for only a few minutes, every
token minted for a new scope re-presents it, and the apply and bootstrap stages
can outlast it. Workflows that wait within a single step, or mint a token after
a long wait (the maintenance, Postgres migration and SharePoint validation
workflows), renew the sign-in from inside the step with [`deploy/azure-federated-signin.sh`](../../deploy/azure-federated-signin.sh)
instead. The harness is tenant-parameterized — no environment-specific
value is baked in. To run it by hand, supply the tenant's public host and an
operator-obtained bearer token by environment; the probe never mints a token of
its own:

```bash
AUTH_TOKEN="$(az account get-access-token \
  --scope "$SAGE_AUDIENCE/.default" --query accessToken -o tsv)" \
  BASE_DOMAIN=example.org \
  PREFLIGHT_EXPECTED_VAULTS=cloud_validation \
  PREFLIGHT_VAULT_SOURCE=document_store \
  deploy/cloud-preflight.sh
```

`SAGE_FQDN`/`CAS_FQDN` default to `sage.<BASE_DOMAIN>`/`cas.<BASE_DOMAIN>`; the
DNS verification record and Key Vault wildcard certificate are checked against
`BASE_DOMAIN`. Run `deploy/cloud-preflight.sh --dry-run` to print the full check
inventory (each check's prediction and its anti-coincidental control) without
touching the network; the script header documents every parameter and seam. A
non-zero exit means at least one layer failed — read the matrix, fix the layer,
redeploy, and re-run.

## Deletion protection

The durable state the profile cannot reconstruct is the Postgres server's. The
relational-store module declares its `CanNotDelete` lock unconditionally, so the
protection is template state: a resource group rebuilt from a clean checkout
comes up protected, with no out-of-band step to remember. The lock blocks only
the delete verb — ARM updates and the in-VNet bootstrap job run unaffected, so
re-deploying stays idempotent. Deleting the server is therefore a deliberate two
steps: remove the lock, then delete.

The block reaches the whole group. A `CanNotDelete` lock on any resource refuses
deletion of its containing resource group too, so `az group delete` fails with
`ScopeLocked` while any lock in the group stands — including the rebuild-from-clean
case this section exists for, which begins with exactly that operation. Removing
one lock is not enough: clear every lock the group holds first.

```bash
az lock list --resource-group "$RESOURCE_GROUP_NAME" -o table
```

A lock applied by hand before the declaration existed is adopted only if it sits at
the same scope *and* carries the same name — ARM identifies a lock by both, so a
same-named lock on the resource group is a different resource from one on the
server. The declared lock is scoped to the server and its name derives from
`environmentName`, while a hand-applied lock sits wherever the operator put it under
whatever name they typed; unless both coincide, the two are separate child resources
and the deployment creates its own. Both are
`CanNotDelete` and the stricter wins, so the state is safe but divergent —
confirm the declared lock exists, then delete the hand-made one so the live
resource group matches the template.

The Key Vault has no lock. Its protection is soft delete, which is on
unconditionally; purge protection is the `enableKeyVaultPurgeProtection`
parameter, off by default. That default is a decision, not an oversight: the
setting is irreversible (Azure refuses `false` once it is applied) and
vault-wide, so on a vault whose secrets are shared with another workload,
enabling it commits that workload to a deletion block for the full soft-delete
window. Enable it for a tenant whose vault holds CAS secrets alone.

## Adding a tenant

Adding a tenant is configuration, not a code change: there is no per-tenant file
in the repository and no workflow edit.

1. Run the [per-tenant setup](#per-tenant-setup-one-time) for the new tenant —
   create its deploy identity and its environment-subject federated credential,
   run the role script (which creates the resource group), and create its
   protected GitHub Environment with its variable set.
2. Complete [first registry setup](#first-registry) and Stage 0. Dispatch
   `infra` with `prepare_images_only=true`. This builds and scans the pair
   without applying infrastructure. Use the [initial apply procedure](#initial-apply)
   to provision the standalone identities and vault, seed the secrets,
   certificate and vault source, enable grants and apply the verified digests.
3. Confirm any required pre-binding DNS verification from the initial apply
   procedure. Publish the remaining DNS records ([Stage 4](cloud-deploy-stages.md#stage-4--dns-publication-provider-agnostic-manual))
   after obtaining the application coordinates. Confirm the seeded site and
   drive IDs are in the Environment and complete the deploy identity's
   `Sage.Reader` grant (step 5) before preflight.
4. Dispatch the normal workflow with preparation off. Confirm the [post-deploy preflight gate](#post-deploy-preflight-gate) reports
   every layer green before treating the tenant as live.


## Retiring the MCP Admin alias from an existing deployment

The supported mounts are `/mcp` and `/mcp_maint`. Deploy the retirement release
before applying the following cleanup. The release removes the Admin discovery
operation from Bicep and rejects the retired transport and discovery paths with
404. An existing dedicated discovery operation bypasses the API policy, however,
so it must also be removed from the running gateway.

Subscription deployments are incremental: removing a declaration does not delete
an existing APIM child resource. The targeted utility removes only operation
`oauth-protected-resource-mcp-admin` and its child policy. Resolve the target
resource group, APIM service and API from the intended tenant's current deployment;
do not reuse coordinates from another tenant. Preview first:

```bash
python3 deploy/retire_mcp_admin.py apim --resource-group "$RESOURCE_GROUP_NAME" --service-name "$APIM_SERVICE_NAME" --api-id "$SAGE_API_ID"
python3 deploy/retire_mcp_admin.py apim --resource-group "$RESOURCE_GROUP_NAME" --service-name "$APIM_SERVICE_NAME" --api-id "$SAGE_API_ID" --apply
```

The command verifies absence through a fresh operation-list read; repeated runs
are safe. Azure read/write failures fail the command instead of being interpreted
as already absent. Do not switch the deployment to complete mode to remove this
one operation. Run the separately permissioned [Entra identity cleanup](entra-app-registrations.md)
to trim the retired resource URI and retain its readback evidence.

The normal post-deploy preflight includes `mcp_admin_retired`. On the first
retirement deployment it intentionally reports failure while the retained APIM
operation still serves metadata. Complete the reviewed targeted cleanup and rerun
preflight; do not treat the initially failed preflight as a successful rollout.
This check requires working root discovery and an authenticated `/mcp_maint`
roundtrip, then verifies anonymous/authenticated GETs to the old mount, slash and
SSE paths and old metadata URL return 404 without OAuth challenges, plus an
authenticated legacy initialize POST returning 404. A dead edge cannot pass the
retirement check. Supported mount discovery, JWT enforcement, and resource-token
checks must also pass. Directory absence is proved by cleanup readback, not by
these HTTP checks. Local tests validate fixtures, policy shape and Bicep compilation;
retain live results before marking any deployed tenant remediated.

## Removing orphaned logger-credential named values

API Management stores a logger credential supplied as a plain value in an
auto-generated secret named value, with display name
`Logger-Credentials--<hex>`, and keeps a `{{name}}` reference to it in the
logger. Every write of that credential mints a new value. The one it replaced is
never removed. A gateway deployed from a template that passed the Application
Insights logger's identity client id inline therefore gained one such value per
deployment.

The template now supplies that client id through the fixed-name named value
`appinsights-logger-identity-client-id`, and the logger references it. The
gateway already stores the credential as such a `{{name}}` reference, so a
supplied reference is expected to be kept as given and later deployments to add
none. Confirm it after a deployment by checking that the number of
`Logger-Credentials--*` values did not grow. Values minted
before that change remain until removed. Remove them with the targeted utility.
It deletes only logger-credential values that are auto-generated, secret, not
Key Vault-backed, and referenced by no logger (by name or display name). It
deletes nothing if a read fails, if the logger list comes back empty, or if a
logger references a named value it cannot find.

Run it between deployments, never while one is in flight. Resolve the resource
group and APIM service from the intended tenant's current deployment. Preview
first. The preview lists the logger-credential values it keeps (the ones a
logger references) separately from those it would delete; check that the
logger's current reference is among the kept ones:

```bash
python3 deploy/apim_logger_credentials_cleanup.py --resource-group "$RESOURCE_GROUP_NAME" --service-name "$APIM_SERVICE_NAME"
python3 deploy/apim_logger_credentials_cleanup.py --resource-group "$RESOURCE_GROUP_NAME" --service-name "$APIM_SERVICE_NAME" --apply
```

The apply run re-reads the named values and fails if any deleted value is still
present. Repeated runs are safe. Afterwards, send an authenticated request
through the gateway and confirm both that it succeeds and that it appears in the
gateway's Application Insights resource (its `requests` table) a few minutes
later. The logger still authenticates through its referenced value.
