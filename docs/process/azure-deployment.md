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
environment-scoped secret or variable. Adding a tenant is authoring an Environment
and its settings, not editing the stack.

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
runs `scripts.check_abstraction_model` daily against Azure's model catalog for
the deployment region. It fails when a newer Haiku is offered, when the pin is
not offered, or when the pin's published retirement date is 60 days away or
less. Only offers a Foundry deployment could use count: hosted on Azure, sold as
Global Standard, and generally available. A failing run is the prompt to bump the
pin. While the cloud profile still calls the publisher's own API, this catalog is
a stand-in for it: the publisher can release or retire a model there on a
different date, and the check does not see that.

#### The check's identity

The check signs in as an Entra application of its own, federated to the GitHub
environment `model-catalog`. It holds one custom role with one action, reading
the regional model catalog, at subscription scope because the catalog is read
there. It stores no credential, and the role lets it change nothing. The deploy
identity is not used: it can change production, and it holds no right to read
the catalog. Until this setup is done the scheduled run fails rather than
skipping.

Create the GitHub environment first, with the protections step 4 below
describes, so the credential never trusts an unprotected one. Then create the
identity and set the environment's settings:

```bash
REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
SUBSCRIPTION_ID="$SUBSCRIPTION_ID" REPO="$REPO" deploy/bootstrap/model-catalog-identity.sh

gh secret set AZURE_CLIENT_ID       --env model-catalog --body "<client id it printed>"
gh secret set AZURE_TENANT_ID       --env model-catalog --body "$(az account show --query tenantId -o tsv)"
gh secret set AZURE_SUBSCRIPTION_ID --env model-catalog --body "$SUBSCRIPTION_ID"
gh variable set LOCATION              --env model-catalog --body "<region>"
```

`LOCATION` is the tenant's `location` deployment parameter. The script is safe
to re-run. It refuses an application that carries any other credential, or any
other role assignment that applies to this subscription, before it writes
anything; it does not look at other subscriptions, directory roles or group
memberships. Dispatch the workflow once: only a real run shows that the sign-in
and the catalog read work.

#### Serving the model through Microsoft Foundry

`abstractionProvider` selects the route to that model. The default, `anthropic`,
calls the publisher's own API with the key in Key Vault and is billed by the
publisher. `foundry` calls a Microsoft Foundry deployment that
[`foundry.bicep`](../../infra/modules/foundry.bicep) creates in the tenant's
resource group. Its usage is billed to the subscription through Azure
Marketplace, and there is no key: sign-in by key is disabled on the resource, and
SAGE's managed identity holds `Cognitive Services User` on it.

Before selecting it, settle these with whoever can bind the organization:

- **The Marketplace offer.** Creating the deployment accepts the publisher's
  terms for the organization named in `foundryOrganizationName`, which must be
  its legal name.
- **Quota.** `foundryCapacity` is the deployment's allowance in thousands of
  tokens per minute, and the subscription's quota for the model bounds it. It
  also sets the largest input one abstraction request may carry, because a
  request larger than a minute's allowance could never be admitted. SAGE waits
  out throttling for up to two minutes per request; a document still refused
  after its retries is recorded as a failed abstract. Those attempts count
  against the document's generation allowance, so regenerating it may need a
  `reprocessing_decision`; the bulk maintenance command supplies one.

To move a tenant:

1. Re-run [`deploy-identity-roles.sh`](../../deploy/bootstrap/deploy-identity-roles.sh)
   for its deploy identity. It registers the `Microsoft.CognitiveServices` and
   `Microsoft.SaaS` providers and admits the one new role to the identity's condition.
2. Create the resource under an operator's own sign-in, as a subscription owner.
   This accepts the Marketplace offer, which may need subscription rights the
   deploy identity deliberately lacks, and it shows whether the subscription is
   admitted to the model while SAGE is still on its current route. Select the
   tenant's subscription first (`az account set`), and use the values step 3
   sets, since a later deploy changes the resource to match those:

   ```bash
   SAGE_PRINCIPAL_ID="$(az identity show --resource-group "$RESOURCE_GROUP_NAME" \
     --name "id-sage-$ENVIRONMENT_NAME" --query principalId -o tsv)"
   MODEL="$(sed -n "s/^param abstractionModel string = '\(.*\)'$/\1/p" infra/main.bicep)"
   az deployment group create --name foundry --resource-group "$RESOURCE_GROUP_NAME" \
     --template-file infra/modules/foundry.bicep \
     --parameters location="$LOCATION" abstractionModel="$MODEL" capacity=40 \
       organizationName="<legal name>" countryCode=US industry=other \
       sagePrincipalId="$SAGE_PRINCIPAL_ID" \
       tags="{\"project\":\"CAS\",\"environment\":\"$ENVIRONMENT_NAME\",\"managedBy\":\"bicep\"}"
   ```

3. Set the environment's settings and dispatch a deploy. The app tier waits for
   the Foundry module, so if that module fails SAGE stays on its current route:

   ```bash
   gh variable set ABSTRACTION_PROVIDER      --env "$ENVIRONMENT" --body "foundry"
   gh secret set FOUNDRY_ORGANIZATION_NAME --env "$ENVIRONMENT" --body "<legal name>"
   # Optional; unset means US, other and 40.
   gh variable set FOUNDRY_COUNTRY_CODE      --env "$ENVIRONMENT" --body "US"
   gh variable set FOUNDRY_INDUSTRY          --env "$ENVIRONMENT" --body "other"
   gh variable set FOUNDRY_CAPACITY          --env "$ENVIRONMENT" --body "40"
   ```

4. The preflight's `foundry_deployment` check reads the deployment, its model,
   its sign-in setting and SAGE's grant. It sends nothing to the model, so also
   ingest a document into the validation vault and confirm that its abstract
   completes.

Setting `ABSTRACTION_PROVIDER` back to `anthropic` and deploying restores the
other route as long as its key is still in Key Vault. The Foundry resource stays,
unused and without a charge for idle time. If it is not wanted, delete and then
purge it: a deleted account is retained for a time, holding its quota and its
name, which a later deploy would need again.

An image built before this route existed cannot read its configuration. A
recovery rollback to one is refused while `ABSTRACTION_PROVIDER` is `foundry`;
set it to `anthropic` first, with that route's key still in Key Vault. The
infrastructure still scopes a grant to the `anthropic-api-key` secret on either
route, so the secret must exist even in a tenant that starts on Foundry.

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
    abstractionProvider="$ABSTRACTION_PROVIDER" \
    foundryOrganizationName="$FOUNDRY_ORGANIZATION_NAME" \
    foundryCountryCode="$FOUNDRY_COUNTRY_CODE" \
    foundryIndustry="$FOUNDRY_INDUSTRY" \
    foundryCapacity="$FOUNDRY_CAPACITY" \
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
| `Contributor` | resource group | the resources themselves, the resource-group update, and the Log Analytics query reads the deploy's pgvector version report uses |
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

### 4. Create the Environment and its settings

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

Then set the tenant's parameter set on that environment, not repository-wide, so
each tenant's set is isolated. Workflow logs for a public repository are public,
and the runner prints every step's settings there. It hides secrets and never
variables, so a setting that identifies the tenant is an **environment secret**
and a generic one is an **environment variable**. The list is in
[`deploy/workflow_privacy.py`](../../deploy/workflow_privacy.py), and a required
test refuses a workflow that reads one from the wrong place. None of these is a
credential. GitHub cannot show a secret again, so keep your own private copy.

```bash
TENANT_ID="$(az account show --query tenantId -o tsv)"
gh secret set AZURE_CLIENT_ID       --env "$ENVIRONMENT" --body "$APP_ID"
gh secret set AZURE_TENANT_ID       --env "$ENVIRONMENT" --body "$TENANT_ID"
gh secret set AZURE_SUBSCRIPTION_ID --env "$ENVIRONMENT" --body "$SUBSCRIPTION_ID"

# Bicep parameter set (one value per tenant coordinate):
gh variable set ENVIRONMENT_NAME      --env "$ENVIRONMENT" --body "<environmentName>"
gh variable set LOCATION              --env "$ENVIRONMENT" --body "<region>"
gh secret set RESOURCE_GROUP_NAME   --env "$ENVIRONMENT" --body "<resourceGroupName>"
gh secret set SAGE_AUDIENCE         --env "$ENVIRONMENT" --body "<api://sage-app-id>"
gh secret set PUBLISHER_EMAIL       --env "$ENVIRONMENT" --body "<ops@example.org>"
gh secret set BFF_OIDC_CLIENT_ID    --env "$ENVIRONMENT" --body "<bff-client-id>"
gh secret set MCP_CLIENT_ID         --env "$ENVIRONMENT" --body "<mcp-client-id>"
gh secret set BASE_DOMAIN           --env "$ENVIRONMENT" --body "<example.org>"
# Optional coordinates (set once the bootstrap scripts emit them):
gh secret set POSTGRES_AAD_ADMIN_OBJECT_ID      --env "$ENVIRONMENT" --body "<object-id>"
gh secret set POSTGRES_AAD_ADMIN_PRINCIPAL_NAME --env "$ENVIRONMENT" --body "<principal-name>"
gh secret set SHAREPOINT_SITE_ID    --env "$ENVIRONMENT" --body "<site-id>"
gh secret set SHAREPOINT_DRIVE_ID   --env "$ENVIRONMENT" --body "<drive-id>"
# Preflight expectations. The list names every vault the deploy gate requires
# the server to have registered, and the gate fails closed on a missing one.
# Name only vaults this tenant actually has: at bring-up that is
# exactly `cloud_validation`, the one vault the bring-up procedure creates.
# Vaults added later through the maintenance surface can be appended once
# they exist; a vault that only exists in
# a local development environment must never appear here, because the gate would
# then fail closed on every deploy forever. Separate appended ids with a bare
# comma and no spaces -- the gate splits on the comma alone, so a leading space
# becomes part of the id and the vault reads as missing.
# Set this only after the validation vault has actually been created through
# the maintenance surface (sharepoint-vault-source.md §5). Knowing the
# SHAREPOINT_* coordinates above is a weaker condition and does not imply it:
# the bootstrap script emits them without creating any vault, and until a
# vault exists the gate fails on zero vaults whatever this list holds.
gh secret set PREFLIGHT_EXPECTED_VAULTS --env "$ENVIRONMENT" --body "cloud_validation"
gh variable set PREFLIGHT_VAULT_SOURCE    --env "$ENVIRONMENT" --body "document_store"
# Optional. Days before the wildcard certificate's expiry at which the
# preflight's wildcard_tls_expiry check fails the deploy; unset means 30.
# gh variable set PREFLIGHT_TLS_EXPIRY_WINDOW_DAYS --env "$ENVIRONMENT" --body "30"
```

A secret that is missing or misspelled reaches a workflow blank. A deployment
therefore checks every setting before it builds or changes anything, and stops
with the name of any that is blank. Declare a setting this tenant really leaves
blank, such as the generation of a tenant on its original database:

```bash
gh variable set SETTINGS_LEFT_BLANK --env "$ENVIRONMENT" --body "POSTGRES_GENERATION,FOUNDRY_ORGANIZATION_NAME"
```

Only an optional setting can be listed. Until the validation vault exists, list
its preflight expectation too. Remove a name once the setting has a value.

**Moving an existing tenant.** A tenant set up when every setting was a variable
must be moved before its next run. Until then each workflow stops at the settings
check and changes nothing.

1. Set each secret above, and `ACR_LOGIN_SERVER`, from the variable of the same
   name. Do the same for the three Azure ids in `model-catalog`, and in the
   separate [performance environment](azure-ingest-performance-stack.md#scoped-operator-bootstrap-and-handoff)
   if the tenant has one.
2. Set `SETTINGS_LEFT_BLANK`.
3. Run a preparation-only dispatch, then a deployment.
4. Delete the variables that are now secrets. Nothing reads them.

Complete the role grants, [registry setup](#first-registry) and tenant
settings before dispatch. Follow the [initial apply](#initial-apply) sequence
for a new tenant.

### 5. Grant the deploy identity access to SAGE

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

Grant the `Sage.ReadWrite` application role, the only one SAGE declares. The
preflight only reads, but the role lets the deploy identity **read and write
every vault** on the REST and MCP surfaces, maintenance operations included.
SAGE has no narrower role, so anyone who can mint a token as this identity can
change vault content; protect its federated credential and its GitHub Environment
accordingly. The grant does not make the deploy identity an owner of the SAGE
registration. On a tenant whose registration still declares `Sage.Reader`, the
former name of the role, first complete
[Renaming the application role](entra-app-registrations.md#renaming-the-application-role).
Run this after the [Entra app-registrations bootstrap](entra-app-registrations.md)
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
SAGE_READWRITE_ROLE_ID="$(az ad sp show --id "${SAGE_SP_ID}" \
  --query "appRoles[?value=='Sage.ReadWrite'].id | [0]" -o tsv)"
DEPLOY_SP_ID="$(az ad sp list --filter "appId eq '${APP_ID}'" --query '[0].id' -o tsv)"

EXISTING="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" \
  --query "value[?principalId=='${DEPLOY_SP_ID}' && appRoleId=='${SAGE_READWRITE_ROLE_ID}'].id" \
  -o tsv)"
if [ -z "$EXISTING" ]; then
  az rest --method POST \
    --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${DEPLOY_SP_ID}/appRoleAssignments" \
    --body "{\"principalId\":\"${DEPLOY_SP_ID}\",\"resourceId\":\"${SAGE_SP_ID}\",\"appRoleId\":\"${SAGE_READWRITE_ROLE_ID}\"}"
fi
```

The grant is idempotent — the lookup finds a pre-existing assignment and skips
the POST — so a re-provision or a fresh-tenant bring-up reaches the same state
without a manual hand-grant, and a failed POST surfaces instead of being
discarded. `SAGE_APP_ID` is found by exact display name; check that it resolved
to one value.

## Container images and the ACR push

The [`CI`](../../.github/workflows/ci.yml) workflow builds the SAGE and CAS BFF
images and runs the container smoke tests on every push to `main` or
`v4` and merge-group entry, and on a pull request when the image recipe or the embedding
trial's surface changes (see [branch protection](branch_protection.md)), via the
shared reusable [`build-images`](../../.github/workflows/build-images.yml)
workflow with the push **disabled** — CI is the regression gate, not a publisher.
The daily [image-cache](../../.github/workflows/image-cache.yml) workflow
also builds and smoke-tests both images without publishing them.

For forward deployments and initial image preparation, the
`infra` build job calls the same workflow with push enabled for the selected
tenant. Rollback skips that build. [Recovery preparation](#image-based-recovery)
can separately rebuild the earlier source with the reviewed package update.

The `dispatch` job refuses a forward run of a commit CI has not tested, however
it was dispatched (see [branch protection](branch_protection.md)). Set
`allow_red_main` to deploy anyway. The override does not cover a CI state the
job could not read. Recovery is not held to this check, because it does not
build the current commit.

**Smoke tests run on non-push builds.** The pinned base images and lockfiles
keep application dependencies consistent. SAGE also pins its model revision.
Both runtime images install Debian updates from moving package indexes.
The `APT_REFRESH` argument keys those layers by UTC date. Cache eviction or
a later build date can change the packages installed from the same commit.

Only the daily build writes the shared layer cache. CI and tenant push
builds read it. Once that build has run, a same-day build can reuse its
package layers until they are evicted. A dependency change that lands later in
the day is rebuilt by each build until the next one. Writing on every main push previously displaced dependency
layers from the repository's 10 GB Actions cache, and writing from a tenant
push held the deployment open after its images had been pushed.

The deployment job scans the pushed images separately. For forward images,
BuildKit reports each root digest. The job checks the release tag against
that root. Recovery uses verified immutable roots directly. In both cases
the job selects each image's Linux amd64 manifest, excluding attestations. Trivy scans the digest reference
with the same pinned binary, OS package selection, HIGH/CRITICAL threshold,
fix availability and expiring exceptions as CI. A scanner error fails the gate.
Immediately before apply the job resolves the selected pair again, checks
the tags for forward images and validates both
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
test -n "$ACR_LOGIN_SERVER" && gh secret set ACR_LOGIN_SERVER --env "$ENVIRONMENT" --body "$ACR_LOGIN_SERVER"
```

### Private release evidence

The tenant registry must disallow anonymous pulls. Its access and retention
policy applies to the scratch images in `cas-release-evidence`. Each contains
only `/receipts.json`. A deployment writes the tags `RUN_ID-ATTEMPT-scan`,
`RUN_ID-ATTEMPT-preview` and `RUN_ID-ATTEMPT-serving`. The last adds the original apply approval, active revision and configured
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

#### Read a deployment's change preview

The preview names every resource it would touch, so the public log says only that
it was kept. A preview that fails still shows the error code, message and template
line in the log, with identifiers replaced. To read a kept one, set `ACR`,
`RUN_ID` and `ATTEMPT` for the run and authenticate Docker to that registry:

```bash
set -euo pipefail
cid="$(docker create "$ACR/cas-release-evidence:$RUN_ID-$ATTEMPT-preview" /unused)"
docker cp "$cid:/receipts.json" - | tar -xO | jq -r '.[].text'
docker rm "$cid" >/dev/null
```

#### Search workflow logs for tenant details

The required check in `tests/infra/test_workflow_log_privacy.py` reads workflow
files, not the scripts they call, and cannot recognize every way to print something.
Search the log of the first run after any change to a workflow that signs in to
Azure, or to a script it calls.

To confirm that a run published nothing it should not, download its complete log
and any artifacts, then search them for the real values. Keep the values in a JSON
file outside the repository that only you can read. It maps each setting or
resource name to its value, or to a list of values:

```bash
gh api "repos/$REPOSITORY/actions/runs/$RUN_ID/logs" > "$LOG_FOLDER/$RUN_ID.zip"
python3 deploy/workflow_privacy.py scan --values "$VALUES_FILE" "$LOG_FOLDER"
```

It prints names and counts, never a value. It first plants each value in a control
file and stops if it cannot find one. Exit status 0 is clean, 1 means a value was
found and 2 means the search could not run, for example because a name in the
file has no value. Status 3 means the only matches are a vault whose name is also
an ordinary word in this repository. Read those yourself.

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
Keep the write freeze if the outcome is unknown. Rollback refuses
active or unverified job state.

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
execution and extension updates on rollback. Check preflight, the serving
receipts and representative reads and traversals for each vault. An image
change leaves subsequent source and database writes in place. The normal
forward dispatch omits all recovery inputs.

### Data compatibility for image recovery

Use recovery images that support PostgreSQL vault configuration (CAS-ADR-064).
Recoveries must preserve the current vault configuration and graph data.

The recovery image must also accept the application-role name Entra currently
issues, and any other name still carried by a token issued in the last 24
hours. By default, an image from before SAGE accepted `Sage.ReadWrite` refuses
every application on a tenant whose role has been renamed, and the preflight
reports the `403` only once that image is serving. Before dispatching such a
recovery, put the `auth.required_roles` setting that accepts both names on
`main`, as
[Renaming the application role](entra-app-registrations.md#renaming-the-application-role)
describes. Do not rename the role back instead: a serving image that accepts only
the new name would then refuse every application.

### Historical compatibility notes for the retired rollback

The retired rollback targeted a reader that used file-backed configuration. It
understood only these edge type names: `supersedes`, `derived_from`,
`instantiated_from`, `covers`, `references`, `bundles_with`,
`authoritative_for`, `depends_on`, `sync_target`, `retracts` and `merged_from`.
A vault created with only PostgreSQL configuration was invisible to that build.

Rollback preparation at the time used `get_vault_stats` and
`list_staging_edges` to inventory other types. `list_edge_types` reported
definitions without counts, including the built-ins `covers`, `bundles_with`
and `instantiated_from` when their origin was `auxiliary`. The old cleanup
procedure removed configuration references, deleted stored edges, dismissed
staged candidates and removed their registry entries in that order. A
remaining reference caused `edge_type_in_use`. The cleanup also depended on
preventing new edges from being written during the transition.

On the old reader, unrecognized types failed edge-search and staging-list
pages. Traversal omitted unrecognized edges and logged a warning. Restoring
writes from that reader also depended on the optional built-in's definition
being writable and using `transitive_both`; the PostgreSQL trigger and
foreign key otherwise refused the write, which reached REST callers as HTTP
500. These historical limitations explain the retirement. Preserve edges,
staging data and edge-type configuration during current image recovery.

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

For ordinary and migration deployments, Azure convergence can precede vault
discovery. The `vault_load` check probes immediately and polls every five
seconds only when a valid HTTP 200 inventory is empty or lacks an expected
ID from the configured list. Without a list, one vault suffices.
A single 180-second deadline includes requests and connection warm-up.
HTTP errors (including 401 and 403) and malformed inventories fail immediately.
The probe uses Python 3 for JSON validation and monotonic time. Check the
attempt and elapsed-time log for missing IDs or an empty inventory. On timeout
the matrix reports the last shortfall and dependent checks skip. Only the
successful inventory supplies the vault for subsequent reads.

A manual pass cannot make a failed workflow eligible for recovery. Verify the
successful workflow and its recovery evidence before selecting a source run.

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

## Long batches and the gateway

A batch upload and a run that regenerates deferred abstracts each answer with one
event stream that stays open until the run ends. On a hosted deployment that
stream passes through API Management. Azure documents a four-minute limit on an idle
connection and [no support for long-running connections in the Consumption tier](https://learn.microsoft.com/azure/api-management/how-to-server-sent-events),
which is the default of `apimSku`. SAGE writes a line to the stream every 15 seconds
while it works, so the stream is not idle. In a check of a hosted deployment on
2026-12-25, one upload that ran for seven minutes was delivered whole. No longer run
has been tried, and Azure promises none, so treat a longer one as a run that may lose
its client.

A call that answers only once, when its work is done, writes nothing meanwhile. Such
a call is idle to the gateway, and a client has been seen to lose one after about four
minutes.

An event can arrive up to 15 seconds late at a client that accepts a compressed
response: the end of an event is then held until SAGE writes again. Without
compression the same events arrived at once, under the same gateway policy. The
browser backend therefore asks SAGE for these two streams uncompressed. For every
other client SAGE marks them `Cache-Control: no-cache, no-transform` and
`Content-Encoding: identity`, which ask an intermediary not to compress them. Whether
the gateway honors either has to be measured on the deployment. Until it has been, a
client that needs each event at once sends `Accept-Encoding: identity`.

SAGE treats a dropped connection as a client that has left, and so does the browser
backend, which stays connected through a silence longer than the gateway allows:

- **Batch upload.** The file in progress is finished. The files after it are not
  started. Links between the files already stored are made if the request asked for
  them. Send the same files again: a file already stored is recognized by its content
  and reported as `duplicate_content`, not stored twice.
- **Deferred abstracts.** The document in progress is finished and no other is
  started. Start the run again: it takes up the documents still waiting.

If the gateway does not pass the loss on, SAGE cannot see it and finishes the whole
run. Sending the files again is right in that case too.

There is no operation that reports a run's outcome afterwards. Read the documents
themselves, or keep each hosted batch to a length that is known to be delivered.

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
   protected GitHub Environment with its secrets and variables.
2. Complete [first registry setup](#first-registry) and Stage 0. Dispatch
   `infra` with `prepare_images_only=true`. This builds and scans the pair
   without applying infrastructure. Use the [initial apply procedure](#initial-apply)
   to provision the standalone identities and vault, seed the secrets,
   certificate and vault source, enable grants and apply the verified digests.
3. Confirm any required pre-binding DNS verification from the initial apply
   procedure. Publish the remaining DNS records ([Stage 4](cloud-deploy-stages.md#stage-4--dns-publication-provider-agnostic-manual))
   after obtaining the application coordinates. Confirm the seeded site and
   drive IDs are in the Environment and complete the deploy identity's
   `Sage.ReadWrite` grant (step 5) before preflight.
4. Dispatch the normal workflow with preparation off. A new tenant has no
   vault yet, so this first run's [post-deploy preflight gate](#post-deploy-preflight-gate)
   fails its `vault_load` check on zero vaults. Create the validation vault
   ([`sharepoint-vault-source.md`](sharepoint-vault-source.md) step 5),
   dispatch again, and confirm the gate reports every layer green before
   treating the tenant as live.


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

### Automatic retries of hosted maintenance

Only `recompute` and `reabstract` get one automatic retry when the hosted job
fails. Every other command runs once per dispatch. The workflow sets the job's
retry limit on every dispatch and reads it back. If the two differ, or the limit
cannot be read, the run ends with `maintenance job not started` and names both
values. If setting the limit fails, the run ends with the Azure CLI's own error.
In each case nothing has run in the job, and dispatching again is safe. If it is
refused again, check the live value. The job name is the `maintenanceJobName`
output of the tenant's deployment:

```bash
az containerapp job show --name "$MAINTENANCE_JOB" --resource-group "$RESOURCE_GROUP_NAME" --query properties.configuration.replicaRetryLimit --output tsv
```

A redeploy resets the limit to 0. If commands other than `recompute` and
`reabstract` are still refused after that, stop and correct the workflow.

### Read a maintenance run

The workflow log is public, so it shows the command, whether it was applied and
the job's final status. It never shows the vault, the target, the reason or what
the job printed. Read those in Azure. The job and workspace names are the
`maintenanceJobName` and `logAnalyticsCustomerId` outputs of the tenant's
deployment. Find the execution by its start time:

```bash
az containerapp job execution list --name "$MAINTENANCE_JOB" --resource-group "$RESOURCE_GROUP_NAME" --query "[].{name:name, status:properties.status, started:properties.startTime}" --output table
```

Then read what it printed, allowing a few minutes for the lines to arrive:

```bash
az monitor log-analytics query --workspace "$LOG_CUSTOMER_ID" --analytics-query "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(1d) | where ContainerGroupName_s startswith '$EXECUTION-' | order by TimeGenerated asc | project TimeGenerated, Log_s" --output table
```

If that is empty, the container may never have started. The execution record and
the platform's own log say why. Jobs are keyed there by `JobName_s`:

```bash
az containerapp job execution show --name "$MAINTENANCE_JOB" --resource-group "$RESOURCE_GROUP_NAME" --job-execution-name "$EXECUTION" --output json
az monitor log-analytics query --workspace "$LOG_CUSTOMER_ID" --analytics-query "ContainerAppSystemLogs_CL | where JobName_s == '$MAINTENANCE_JOB' | where TimeGenerated > ago(2h) | order by TimeGenerated asc | project TimeGenerated, Log_s | take 200" --output table
```

### Find who calls an operation

Before removing or changing an operation, find everyone who depends on it. SAGE
writes one JSON line to standard output for every authenticated operation call,
in the same shape for the REST API and the MCP tools:

```json
{"event":"operation_call","operation":"search","surface":"mcp","caller":"<tenant id>:<object id>","client":"<client>","agent":"codex","agent_source":"header","agent_trust":"asserted","outcome":"ok"}
```

- `operation` is the published name, which is the same on both surfaces. A tool
  name SAGE does not know is recorded as `unknown_tool`.
- `caller` comes from the validated token: `<tenant id>:<object id>` for a person
  and `app:<client id>` for an application.
- `client` is the application the token was issued to, by its configured name or
  its client id. It is absent when the token names none.
- `agent` is what the caller says it is, and nothing verifies it. `agent_source`
  is `parameter` for an explicit `agent` argument and `header` for the
  `User-Agent`. All three agent fields are absent when the call names none.
- `outcome` is `error` for a refusal, a failure or a response that was cut short.

The line never holds arguments, document or vault ids, names, email addresses or
tokens. These calls leave no line: one whose token was rejected, one to a server
that runs without authentication, an MCP request too malformed to name a tool
and its arguments, and the file transfers at `/upload` and `/download`, which
carry a one-time token instead of an identity. The call that issued the transfer
token is recorded.

List the callers of each operation by day. The workspace is the
`logAnalyticsCustomerId` output of the tenant's deployment. Change `ago(60d)` to
narrow the dates, and add `| where operation == 'search'` before the `summarize`
to ask about one operation:

```bash
az monitor log-analytics query --workspace "$LOG_CUSTOMER_ID" --timespan P60D --analytics-query "ContainerAppConsoleLogs_CL | where TimeGenerated > ago(60d) | where Stream_s == 'stdout' | extend call = parse_json(Log_s) | where tostring(call.event) == 'operation_call' | extend operation = tostring(call.operation), caller = tostring(call.caller), client = tostring(call.client), agent = tostring(call.agent), surface = tostring(call.surface) | summarize calls = count(), errors = countif(tostring(call.outcome) == 'error') by day = startofday(TimeGenerated), operation, caller, client, agent, surface | order by operation asc, day asc, calls desc" --output table
```

Look a caller up by the id after the colon. Use the first command for a person
and the second for an application:

```bash
az ad user show --id "$OBJECT_ID" --query "{name:displayName, signIn:userPrincipalName}" --output table
az ad sp show --id "$CLIENT_ID" --query "{name:displayName}" --output table
```

The records live only in the workspace, which keeps logs for 60 days
(`logAnalyticsRetentionDays` in `infra/modules/foundation.bicep`). An empty
result says nothing about calls older than that, or from before the release that
added the records. Azure charges to keep every log in the
workspace beyond its included period, by volume. A deployment sets the workspace
to the template's value, so check a longer one set by hand before deploying.

### Recompute older document readings

Choose `recompute` in the hosted maintenance workflow. Name the vault twice,
select one or more of `pdf,docx,pptx,xlsx` in the target and optionally add a
cutoff, for example `pdf,docx before=2026-12-24`. The cutoff excludes that
date. Documents with no reading date qualify. Preview with apply off. Read the
selected count, estimate and upper bounds before authorizing costs.

A preview of `source_baseline` ends as a failed run while any changed copy is
refused. Read what either command printed as [described above](#read-a-maintenance-run).

Set a small positive cap in target_extra for the first run. Supply a reason
and enable apply. Repeat with the same reason to continue until only failures
with stated causes remain. Resolve missing files and inspect failed coverage.
A PDF reported as `text recognition failed` keeps its earlier reading, does not
count toward the cap and is selected again by the next run. So is a PDF ingested or
recomputed while recognition failed, which its coverage names as
`text_recognition_failed`. A file that recognition can never read fails every run.

Run `recompute` before `migrate_vault`. The migration marks each document it examines
as read by the current reader without refreshing its coverage, so `recompute` no longer
selects that document. Use `recompute_pipeline` on one that was migrated first.

A spent allowance or consumed embedding requires a new reason to authorize
fresh work. A failed call alone does not establish exhaustion. The report
counts generated abstracts separately from provider calls, including retries.
A revised reading can change section links.

The cap applies separately to each attempt. A failure can trigger one automatic
retry, which selects again and can reach another batch even with the same reason.
Budget for the hosted bound across both attempts. The figures assume the
population at preview time. Preview again if the vault changes.

A reading can advance the projection date before generation fails. A clean
rerun with the same cutoff covers only documents still matching it. Retain the
earlier failure list and preview without the cutoff to locate outstanding
work. Review the wider selection before authorizing another run.
