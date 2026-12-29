# Entra app registrations

The CAS cloud deployment profile (CAS-ADR-042) authenticates every surface with
tokens minted by **one Microsoft Entra issuer**. Three app registrations realize
that model:

- **SAGE** is an **OAuth resource server** — it exposes the scopes and app roles
  that authorize calls to its REST and MCP surfaces.
- **The CAS BFF** (the app backend, a backend-for-frontend) is a **confidential
  client** — it signs users in with the authorization-code flow and calls SAGE
  with a **delegated SAGE token** for the signed-in user, never as a service
  principal.
- **The public MCP client** is a **public client** (authorization-code + PKCE, no
  secret) — a standards-default MCP client authenticates directly against Entra
  through the DCR-compatibility facade at the SAGE edge (CAS-ADR-042), since
  Entra offers no real Dynamic Client Registration (RFC 7591).

Access is gated on membership in a single provisioning group (CAS-ADR-044), at
the **SAGE resource** itself and at both interactive clients — the BFF and the
public MCP client. The resource gate is what makes it hold for every client:
Entra issues a token for the SAGE audience only to a principal assigned to the
SAGE application, whichever client asks — the BFF, the MCP client, Azure CLI,
or any other app.

This runbook is the procedure that creates those registrations and the sign-in
gate. The concrete auth binding for the `cloud` profile is enumerated in the
*SAGE Deployment Profile Bindings* steering document (the binding roster
CAS-ADR-042 points to); this file is the operational how-to, not the binding
record.

Auth is **profile-gated**: the `local` profile runs with no auth at all, so these
registrations matter only to the `cloud` profile.

> Like the deploy identity in [`azure-deployment.md`](azure-deployment.md), the
> registrations are Microsoft Entra directory objects, not Azure resources. They
> are created **once, by hand**, in your tenant — the steps below are idempotent
> so a re-run reconciles rather than duplicates. They physically exist only after
> this procedure is run; the repo artifact is the procedure itself.

**Codified as [`deploy/bootstrap/entra-app-registrations.sh`](../../deploy/bootstrap/entra-app-registrations.sh).** That script is the executable substance of this procedure (CAS Cloud Deployment Discipline, Principle 3); this runbook documents it.

## Chosen approach: scripted `az`/Microsoft Graph, not Bicep

These registrations are provisioned by the scripted **`az ad`/`az rest`
Microsoft Graph** procedure below — a one-time bootstrap, run by an operator with
directory-admin rights, exactly as the CI deploy identity is bootstrapped.

The **Microsoft Graph Bicep extension** (declarative `Microsoft.Graph/applications`
resources) was considered and **not adopted**. App registrations are a one-time,
long-lived bootstrap rather than per-deployment resources, and the declarative
route would require granting the CI deploy service principal Microsoft Graph
`Application.ReadWrite.All` — a standing, tenant-wide write capability on every
app registration in the directory. Keeping the registrations out of the Bicep
deployment path keeps that privilege off the pipeline identity. The `az` CLI is
generally available; the Graph Bicep extension is still maturing.

## Prerequisites

Resolve identity coordinates at run time — never paste literals:

```bash
TENANT_ID="$(az account show --query tenantId -o tsv)"
REPO="$(gh repo view --json nameWithOwner -q .nameWithOwner)"   # <OWNER>/<REPO>
```

You will also choose placeholders that downstream work fixes concretely:

- `<BFF_HOSTNAME>` — the cloud hostname the BFF is reachable at. It is fixed when
  the container ingress and the custom domain are provisioned; until then use the
  default ingress FQDN.
- `<AUTH_CALLBACK_PATH>` — the BFF's OIDC redirect path, `app/auth/callback`.
  It is fixed by the BFF login implementation (`CALLBACK_PATH` in
  `app/backend/auth/config.py`), and the codified script defaults to it.
- `<MCP_CLIENT_REDIRECT_URI>` — the public MCP client's registered redirect
  URI(s) (a loopback or custom-scheme callback, not a CAS-controlled hostname);
  resolved against the chosen default MCP client's current documentation, not
  fixed here. A comma-separated list registers one entry per URI, for example
  `<hosted-client callback>,<loopback callback>`. The script trims whitespace
  around each entry and refuses an empty entry (a doubled or trailing comma) or a
  multi-line value before it makes any directory call.
- `<SAGE_PUBLIC_HOSTNAME>` — the public SAGE hostname (the sage custom domain,
  `sage.<base-domain>`), registered as an https identifier URI on the resource
  server. Its host must sit under a domain verified in the tenant.

## Environment selection

Set and retain `ENTRA_APP_SUFFIX` for each environment before running the
bootstrap or the manual commands below. Leaving it unset or empty preserves
`sage-resource-server`, `cas-bff` and `cas-mcp-client`. For example,
`export ENTRA_APP_SUFFIX=staging` selects `sage-resource-server-staging`,
`cas-bff-staging` and `cas-mcp-client-staging`. Use a unique, stable suffix for
each additional environment in the tenant. Reusing or omitting a suffix selects
existing registrations and can replace their SAGE identifier URIs; display names
do not prove hostname ownership.

The provisioning group is independent of this suffix: it defaults to
`cas-sage-users`, shared by environments. Set `PROVISIONING_GROUP_NAME` explicitly
if an environment needs a separate membership boundary. The app suffix never
changes that group name.

For the manual commands, initialize names with the same validation as the
bootstrap, before any directory call:

```bash
# A suffix selects an independent set of applications in a shared tenant.
ENTRA_APP_SUFFIX="${ENTRA_APP_SUFFIX:-}"
if [ -n "${ENTRA_APP_SUFFIX}" ] && ! (
  export LC_ALL=C
  [[ "${ENTRA_APP_SUFFIX}" =~ ^[A-Za-z0-9][A-Za-z0-9-]*$ ]]
); then
  echo "ERROR: ENTRA_APP_SUFFIX must start with an ASCII alphanumeric and contain only ASCII alphanumerics or hyphens." >&2
  exit 1
fi
SAGE_APP_NAME="sage-resource-server${ENTRA_APP_SUFFIX:+-${ENTRA_APP_SUFFIX}}"
BFF_APP_NAME="cas-bff${ENTRA_APP_SUFFIX:+-${ENTRA_APP_SUFFIX}}"
MCP_CLIENT_APP_NAME="cas-mcp-client${ENTRA_APP_SUFFIX:+-${ENTRA_APP_SUFFIX}}"
```

### Reconciliation readiness and failures

Run under the existing interactive Azure CLI directory-admin session, with Python
3 available. The operator must be allowed to update these applications and
service principals and manage tenant-wide delegated permission grants through
Microsoft Graph (`DelegatedPermissionGrant.ReadWrite.All` or another supported
permission). Authorization refusal stops the run; the bootstrap never expands
its own privileges. See Microsoft's [create-grant API](https://learn.microsoft.com/en-us/graph/api/oauth2permissiongrant-post?view=graph-rest-1.0)
for supported delegated permissions and administrator roles.

Each reconciliation phase has a 120-second deadline, including CLI requests,
with polling delays of 1, 2, 4, 8, then at most 10 seconds. Transient service,
throttling and known propagation failures may be retried within that budget.
Malformed reads, denied requests and ambiguous identities fail promptly. Grant
reads follow all pages and accept continuation URLs only for the expected Graph
collection. After a successful or uncertain grant POST, the helper waits for the
exact relationship and never blindly repeats the POST. Missing readback fails
nonzero; rerunning reconciles safely persisted partial work. No deployment
coordinates are printed unless all required phases finish.

Do not rerun against production to validate a code change. Use uniquely suffixed
disposable apps and an explicitly named disposable provisioning group. An omitted
suffix retains the documented unsuffixed behavior and is suitable for simulation
compatibility checks, not live repair testing.

## 1. SAGE resource-server registration

Create (or reuse) the application, give it **four** identifier URIs — the
`api://<SAGE_APP_ID>` audience URI, the `https://<SAGE_PUBLIC_HOSTNAME>`
custom-domain identity, and the two MCP-mount forms of that identity — and
create its service principal. The lookup-then-create guard makes the step
idempotent.

Every lookup in this procedure selects a directory object by **exact** display
name with an OData filter and expects at most one match. `--display-name`
matches by *prefix*, so it could pick up a look-alike such as
`sage-resource-server-old`; and if two objects carry the exact name, the
codified script stops rather than guess between them. Resolve the duplicate in
the directory before re-running. The script also stops on any failed `az` call
instead of continuing past it, so a failed lookup can never read as "absent"
and create a duplicate.

```bash
SAGE_APP_ID="$(az ad app list --filter "displayName eq '${SAGE_APP_NAME}'" \
  --query '[].appId' -o tsv)"
if [ -z "$SAGE_APP_ID" ]; then
  SAGE_APP_ID="$(az ad app create --display-name "${SAGE_APP_NAME}" \
    --sign-in-audience AzureADMyOrg --query appId -o tsv)"
fi

az ad app update --id "$SAGE_APP_ID" \
  --identifier-uris "api://${SAGE_APP_ID}" "https://${SAGE_PUBLIC_HOSTNAME}" \
    "https://${SAGE_PUBLIC_HOSTNAME}/mcp" "https://${SAGE_PUBLIC_HOSTNAME}/mcp_maint"
SAGE_SP_ID="$(az ad sp list --filter "appId eq '${SAGE_APP_ID}'" --query '[].id' -o tsv)"
if [ -z "$SAGE_SP_ID" ]; then
  SAGE_SP_ID="$(az ad sp create --id "$SAGE_APP_ID" --query id -o tsv)"
fi
```

The identifier URIs serve different callers. `api://<SAGE_APP_ID>` is the
audience the BFF's delegated SAGE token and the deploy preflight token target.
The **https identities** exist for the MCP edge: the facade advertises
`https://<SAGE_PUBLIC_HOSTNAME>/Sage.Access` as its scope, and a standards MCP
client sends an RFC 8707 `resource` parameter with `/authorize`. Entra rejects
the request (`AADSTS9010010`, `invalid_target`) unless that parameter **is a
registered identifier URI** of the scope's app — same-origin is not enough; the
match is **byte-for-byte**, verified live on cor-prod. Each mount's
path-inserted protected-resource metadata steers its clients to the
path-carrying mount URI, so the mount forms are the resources clients actually
request. Two hard-won facts shape this set:

- **Trailing-slash forms cannot be registered** — Entra rejects them as invalid
  aliases (`Application alias 'https://…/' value is invalid`). A client that
  round-trips the advertised resource through a URL serializer turns a bare
  origin into `https://<host>/` (the serializer appends the slash to an empty
  path), a form Entra can then never match. This is why the edge's
  protected-resource metadata advertises **path-carrying mount URIs** (the
  path-inserted RFC 9728 documents) rather than the bare host: a URL with a
  path survives serialization byte-identically.
- Scope prefix and resource may be *different* identifier URIs of the same
  app; Entra requires only same-app resolution (e.g. scope
  `https://<host>/Sage.Access` with resource `https://<host>/mcp` is
  accepted).

The client independently requires the advertised resource to match the server
origin it connected to (RFC 9728), which is why the https identities derive
from the custom domain rather than a made-up URI. `--identifier-uris` is a
declarative full-set replace: declare all four together so a re-run cannot drop
any — and re-running the updated invocation is also how a *removed* URI (the
retired SSE-transport endpoint forms) is trimmed from a live tenant. The https
forms require their host under a tenant-verified domain; `az` fails loudly if
it is not. Tokens are unaffected either way — a v2 access token carries the
bare app-id GUID as its `aud` no matter which identifier form the scope used.

> The mount paths (`/mcp` and `/mcp_maint`) are protocol constants of the SAGE
> MCP Streamable HTTP surface, mirrored from the uvicorn mounts. Adding a new
> MCP mount means adding its identifier URI here and its path-inserted
> metadata operation at the APIM edge in the same change.

**Live-tenant remediation when the set changes.** This bootstrap is one-time
per tenant, so a tenant registered before the set changed holds the old set:
the edge advertises a resource the directory does not hold, and a standards
client steered to it dead-ends at `/authorize` with `invalid_target` while
every app-scoped probe stays green. The post-deploy preflight's
advertised-resources registration check fails on exactly this gap. To close
it, run only the `az ad app update --identifier-uris` invocation above,
passing all four URIs: it replaces the one `identifierUris` collection (plain
strings, no generated ids) and touches nothing else. A whole-script re-run is
safe too — it reuses the live scope and role ids — but it re-applies every other
step as well. Then verify by reading the collection back:

```bash
az ad app show --id "$SAGE_APP_ID" --query identifierUris -o json
```

**Retirement of existing Admin identities.** After the retirement
release is deployed, use the targeted utility to remove only
`https://<host>/mcp_admin`, preserving all other currently registered identities.
Preview first, then apply the reviewed change:

```bash
python3 deploy/retire_mcp_admin.py entra --app-id "$SAGE_APP_ID" --hostname "$SAGE_PUBLIC_HOSTNAME"
python3 deploy/retire_mcp_admin.py entra --app-id "$SAGE_APP_ID" --hostname "$SAGE_PUBLIC_HOSTNAME" --apply
```

This requires a directory identity allowed to update that app. The utility reads
`identifierUris`, removes the exact retired value, replaces that collection,
and verifies the complete resulting collection by readback. Do not edit the
app's identifier URIs concurrently with this read/update operation. A repeat run
confirms absence without another write; read or write failures fail the command.
The normal infrastructure workflow does not perform directory bootstrap or this
cleanup. The advertised-resource preflight proves supported identities resolve;
it cannot prove an unadvertised identity is absent. Keep the cleanup readback as
the evidence of directory retirement. Do not rerun the whole bootstrap to trim
one identity.

Expose the delegated scope and app role and pin **v2** tokens before adding
Azure CLI preauthorization. Use the same reconciliation helper as the bootstrap
for these collection writes; hand-written full-set replacements can discard
unrelated permissions. The helper persists `oauth2PermissionScopes`, `appRoles`
and `"requestedAccessTokenVersion": 2`, verifies the readback, then writes the
merged `preAuthorizedApplications` collection and verifies both stages again.
Finally it waits for the resource service principal to expose the enabled scope
and role. A fresh combined write can fail because Graph validates preauthorization
against scopes persisted before the request.

After resolving the resource application and service principal above, run the
following from the repository root. `AZURE_CLI_APP_ID` must be the verified Azure
CLI client ID described below; the full Bash bootstrap performs that check.

```bash
SAGE_OBJECT_ID="$(az ad app show --id "$SAGE_APP_ID" --query id -o tsv)"
RESOURCE_IDS="$(python3 deploy/bootstrap/entra-reconcile.py resource \
  "$SAGE_OBJECT_ID" "$SAGE_SP_ID" "$AZURE_CLI_APP_ID")" || exit 1
read -r ACCESS_SCOPE_ID SAGE_READWRITE_ROLE_ID <<<"$RESOURCE_IDS"
```

Existing Sage.Access/Sage.ReadWrite IDs are retained. Optional `ACCESS_SCOPE_ID` and
`SAGE_READWRITE_ROLE_ID` environment overrides must agree with existing identities;
multiple matching entries or conflicting overrides stop the run, and so does the retired
`SAGE_READER_ROLE_ID` variable. A registration that still declares `Sage.Reader`,
the former name of the role, stops the run before any scope or role is written;
see [Renaming the application role](#renaming-the-application-role). Unrelated
scopes, roles, API settings and preauthorized clients remain intact. Do not edit
these collections concurrently with reconciliation.

The owned permission definitions include these fields:

```json
{
  "api": {
    "requestedAccessTokenVersion": 2,
    "oauth2PermissionScopes": [{"value": "Sage.Access", "type": "Admin"}]
  },
  "appRoles": [{"allowedMemberTypes": ["User", "Application"], "value": "Sage.ReadWrite"}]
}
```

This fragment describes the contract; it is not a standalone PATCH body.

The single `Sage.Access` delegated scope (and the `Sage.ReadWrite` app role) is the
authorization unit for **both** the REST surface and the MCP surface — SAGE does
not mint a separate scope per surface. Surface-specific authorization is enforced
in SAGE's token-validation layer, not by separate registrations here.

`Sage.Access` is **admin-consent-only** (`"type": "Admin"`). Every supported
client is either admin-consented (the BFF in §3, the public MCP client in §4) or
pre-authorized (Azure CLI, below), so none of them needs a user's own consent.
If the scope were user-consentable, any member could grant an arbitrary app
delegated SAGE access.

`Sage.ReadWrite` admits its holder to **every operation**: reads and writes in
every vault, on the REST and MCP surfaces, maintenance included. SAGE declares no
narrower role, so do not assign it to an application that should only read.

`Sage.ReadWrite` admits both member types. `User` is what lets the access group be
assigned to it (see *Gating the SAGE resource* in §2). `Application` is what lets
an application principal hold it and so obtain a client-credentials token, which
is the **app-only** path (CAS-ADR-042). That path needs a per-principal
`Sage.ReadWrite` assignment, as the CI deploy identity has (see
[`azure-deployment.md`](azure-deployment.md)).

`requestedAccessTokenVersion: 2` pins the resource to **v2** access tokens. A
token minted for this audience through the v2 endpoint — the deploy preflight
probe's `/.default` request and the BFF's delegated `Sage.Access` request alike —
then carries
the tenant's v2.0 issuer, the issuer the APIM `validate-jwt` policy and the SAGE
backend validate against. The v1 `--resource` endpoint ignores this setting and
returns an `sts.windows.net` (v1) issuer, so it must not be used to reach SAGE.
Leaving the setting unset regresses a re-provisioned tenant to v1 tokens and a
401 at the edge.

### Renaming the application role

The role was formerly named `Sage.Reader`, though it always admitted writes. A
tenant registered under that name moves to `Sage.ReadWrite` in stages, so that no
caller holds a token the running SAGE refuses. Nobody's access changes, and no
assignment is touched.

Entra puts a role's **name** in a token, while an assignment points to its
**id**. The rename keeps the id, so every holder keeps the role and their next
token carries the new name. SAGE compares names, so it must accept a name before
Entra issues it, and must go on accepting the old one until the last token
carrying it expires. That can take 24 hours: tokens normally last 60 to 90
minutes, but a token-lifetime policy or a managed identity can extend that to a
day.

| Stage | Action | SAGE accepts | Entra issues | To roll back |
|---|---|---|---|---|
| 1 | Deploy SAGE so that it accepts both names | both | `Sage.Reader` | Recover the previous image |
| 2 | Rename the role | both | `Sage.ReadWrite` | Rename it back |
| 3 | Wait at least 24 hours | both | `Sage.ReadWrite` | Rename it back |
| 4 | Deploy SAGE so that it accepts only `Sage.ReadWrite` | `Sage.ReadWrite` | `Sage.ReadWrite` | Make SAGE accept both names again |

By default SAGE accepts only `Sage.ReadWrite`, so stage 1 needs a setting. In
[`container-apps.bicep`](../../infra/modules/container-apps.bicep), add this line
to the `auth:` block of `sageConfigLines`, after `audience`. The BFF's own list,
`bffConfigLines`, does not need it.

```bicep
  '  required_roles: [Sage.ReadWrite, Sage.Reader]'
```

Land the change on `main` and deploy normally. A deployment takes its template
from `main`, so every tenant deployed meanwhile accepts both names; that gives
nobody new access. For stage 4, remove the line the same way, once every tenant
has finished stage 3. A release whose own default lists both names needs no
setting.

The performance trial runs its own SAGE, which this line does not reach. On a
tenant that still issues `Sage.Reader`, add the same line to the `auth:` block in
[`performance-stack.bicep`](../../infra/modules/performance-stack.bicep) before a
service trial, or its requests are refused.

**Rolling back SAGE itself** depends on the stage:

- **Stage 1:** use image recovery to restore the previous image, and leave the
  setting in place. Do not remove it with a normal deployment while Entra still
  issues `Sage.Reader`: that deploys the default, which refuses the name.
- **Stage 4:** put the setting back and deploy normally. If stage 1 used a
  release whose own default lists both names, recover that image instead.

Image recovery changes only the image. The configuration comes from `main` at the
time of the dispatch, not from the deployment being restored.

A deployment states the names it accepts in the `entraBearer` description of its
`/openapi.json`. Read it before stage 2 and after stages 1 and 4.

> **Do not deploy the default to a tenant that still issues `Sage.Reader`.** It
> refuses every application, the deploy preflight included, with a `403`. Do
> stages 1 to 3 first. If it has already happened, recover the previous image or
> do stage 1. People signing in are not affected.

> **An image from before SAGE accepted `Sage.ReadWrite` refuses that name by
> default.** Recovering one after stage 2 without the setting above locks out
> every application, the deploy preflight included, with a `403`. Put the setting
> on `main` first, then dispatch the recovery: the older image then accepts both
> names. Leave the role as it is, and keep the setting until a release that
> accepts `Sage.ReadWrite` by default is serving again. People signing in are not
> affected, because their tokens also carry the `Sage.Access` scope.

For stage 2, work from the repository root as a directory admin. Initialize the
application names with the [environment-selection block](#environment-selection),
then resolve the registration and record who holds the role:

```bash
SAGE_APP_ID="$(az ad app list --filter "displayName eq '${SAGE_APP_NAME}'" \
  --query '[].appId' -o tsv)"
SAGE_OBJECT_ID="$(az ad app show --id "$SAGE_APP_ID" --query id -o tsv)"
SAGE_SP_ID="$(az ad sp list --filter "appId eq '${SAGE_APP_ID}'" --query '[0].id' -o tsv)"
az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" \
  --query "value[].[principalDisplayName, principalType, appRoleId]" -o table
```

Then rename it:

```bash
python3 deploy/bootstrap/entra-reconcile.py rename-role \
  "$SAGE_OBJECT_ID" "$SAGE_SP_ID" Sage.Reader Sage.ReadWrite
```

The command prints the role id once the service principal shows the new name. It
writes only the role collection, keeps every other role, and does nothing if the
rename is already done. It refuses to run if the registration declares both names
(see [below](#a-registration-that-declares-both-names)) or neither. Repeat the
assignment query: the holders and the role id must be the same as before.

Then confirm that Entra issues the new name. As a member of the provisioning
group, sign in again so that the Azure CLI does not reuse a cached token, and
read the `roles` claim. It must show `['Sage.ReadWrite']`:

```bash
az logout
az login --allow-no-subscriptions
az account get-access-token --scope "api://${SAGE_APP_ID}/.default" \
  --query accessToken -o tsv | python3 -c '
import base64, json, sys
segment = sys.stdin.read().strip().split(".")[1]
segment += "=" * (-len(segment) % 4)
print(json.loads(base64.urlsafe_b64decode(segment)).get("roles"))
'
```

The sign-out also ends the directory-admin session. Sign in as an admin again
before any further directory step, a rollback included.

That token also carries `Sage.Access`, so it does not show that SAGE accepts the
role by itself. An application's request does, and it must succeed before
stage 4. Either have the owner of an application that holds the role make a
request with a newly issued token, or rely on the preflight of the next
deployment, which signs in as the deploy identity. A deployment always ships the
head of `main`: dispatch one only for this check if `main` is still the commit
serving, or if you intend to ship what has landed since.

To roll back the rename, swap the two names. Do this only while the serving SAGE
accepts both; after stage 4, first make it accept both again. Otherwise every
application is refused as soon as Entra issues the old name. SAGE must also go on
accepting both for 24 hours after the rename back, until tokens carrying the new
name expire. To recover an image that accepts only `Sage.Reader` sooner than
that, put the setting on `main` first.

```bash
python3 deploy/bootstrap/entra-reconcile.py rename-role \
  "$SAGE_OBJECT_ID" "$SAGE_SP_ID" Sage.ReadWrite Sage.Reader
```

The bootstrap script stops on a registration that declares `Sage.Reader`, so do
not re-run it between a rollback and the next rename.

#### A registration that declares both names

After the rename, do not run the bootstrap from a checkout that predates it. The
older script does not recognize the renamed role, so it adds a second one named
`Sage.Reader` with a new id and assigns the provisioning group to it. The
original role and its holders are untouched, but the current bootstrap and
`rename-role` then both stop, because they cannot tell which role to keep.

Keep the role whose id is the one recorded before the rename; the deploy
identity's assignment carries that id. Then, as a directory admin, remove the
other role:

1. List every assignment with its id. The portal's *Users and groups* page may
   leave out applications, so use the query:

   ```bash
   az rest --method GET \
     --url "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" \
     --query "value[].[id, principalDisplayName, principalType, appRoleId]" -o table
   ```

   Each holder of the stray role must also hold the role being kept; assign that
   first where it is missing. Then remove each stray assignment by its id:

   ```bash
   az rest --method DELETE \
     --url "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo/<assignment-id>"
   ```

2. In the Microsoft Entra admin center, open the SAGE app registration. Under
   *App roles*, compare the ids, disable the stray role, and then delete it.
   Entra does not delete an enabled role.
3. Repeat the assignment query, then re-run the current bootstrap or
   `rename-role`.

### Pre-authorizing Azure CLI for operator-run preflight tokens

An operator hand-minting the bearer that
[`deploy/cloud-preflight.sh`](../../deploy/cloud-preflight.sh) needs (see *Post-deploy
preflight gate* in [`azure-deployment.md`](azure-deployment.md)) runs
`az account get-access-token --scope "api://<SAGE_APP_ID>/.default"`. Verified live
against `cor.org` (2026-07-04): on a fresh SAGE registration this fails
`AADSTS650057` (`invalid_client`) — Azure CLI's own first-party app has no
delegated permission recorded against the SAGE resource, and the `.default`
scope endpoint will not silently grant one the way it would for a resource the
signed-in user has already consented some other client to.

The fix is a `preAuthorizedApplications` entry on the SAGE registration naming
Azure CLI against the `Sage.Access` scope. Azure CLI's app id
(the well-known `04b07795-...` value) is a fixed, Microsoft-published
multi-tenant constant — the same value in every tenant — not a directory object
resolvable at run time the way the Graph app id is in §4: a fresh tenant has no
service principal for it to look up (`az ad sp list --filter "appId eq
'04b07795-...'"` returns empty) until something provisions one, so this manual
step pastes the literal.

The codified [bootstrap script](../../deploy/bootstrap/entra-app-registrations.sh)
pins the same constant without a GUID literal (a durable script may carry none —
the GUID gate): it assembles Azure CLI's id from segments, the way it builds the
default-access app-role id, and checks that against the `appid` claim of a token
`az` already holds. That check is also a guard — `az account get-access-token`
reports the *running* principal's appid, which is Azure CLI's constant only under
an interactive `az login`; under a service principal or managed identity it is
that principal's id, so the script aborts rather than pre-authorize the wrong
app. Run this step as an interactive directory admin. For the helper invocation
above, set `AZURE_CLI_APP_ID` to that well-known `04b07795-...` ID after verifying
the running token names that client. Prefer the full bootstrap, which resolves
and checks it automatically.

The helper first reads back the scope's exact ID/value, enabled state, the role
and token version. Only then does it PATCH `api.preAuthorizedApplications`,
merging Azure CLI's required scope ID with its existing entries. The second
readback confirms this write retained the first stage. Other preauthorized
clients are preserved. A direct `az ad app update --set api...` is not used.

This grants **delegated** (signed-in user) access only. A member of the
provisioning group can mint a SAGE token through their own `az login` session
without a per-app consent screen. That is the same shape of access the BFF
(through its delegated SAGE token) and the public MCP client already get through their own
registrations in §3 and §4.

Pre-authorization does **not** bypass the group gate. Because the SAGE resource
requires assignment (§2), Entra refuses a non-member's request at token issuance
(`AADSTS50105`), whichever client makes it. Pre-authorization also changes
nothing about app-only (client-credentials) access, which is governed by the
`Sage.ReadWrite` role assignment described above.

## 2. SAGE access-provisioning group (CAS-ADR-044)

A single directory security group gates SAGE access: membership is **binary**
and **SAGE-wide**, enforced uniformly across every interactive surface — the
browser client and the public MCP client alike (CAS-ADR-044). Every gating step
— the SAGE resource below, the BFF in §3 and the MCP client in §4 — assigns this
**same** group, lookup-then-create; whichever step runs first on a fresh tenant
creates it, the others reconcile.

```bash
PROVISIONING_GROUP_NAME="${PROVISIONING_GROUP_NAME:-cas-sage-users}"
PROVISIONING_GROUP_ID="$(az ad group list \
  --filter "displayName eq '${PROVISIONING_GROUP_NAME}'" --query '[].id' -o tsv)"
if [ -z "$PROVISIONING_GROUP_ID" ]; then
  PROVISIONING_GROUP_ID="$(az ad group create --display-name "$PROVISIONING_GROUP_NAME" \
    --mail-nickname "$PROVISIONING_GROUP_NAME" --query id -o tsv)"
fi
```

### Gating the SAGE resource

Gate the SAGE resource service principal on the group. With assignment required
on the resource, Entra issues a token for the SAGE audience only to an assigned
principal. That covers every route to a token: the BFF (for its delegated SAGE token),
the public MCP client, Azure CLI, an app a member signs in through, or an
application acting as itself. A non-member is refused at token issuance
(`AADSTS50105`). An application principal without a `Sage.ReadWrite` assignment is
refused in the same way.

The group is assigned to `Sage.ReadWrite`, the role the registration declares for
users. (The all-zero default-access role used for the two clients below is for
applications that declare no roles.) As a result, members' delegated tokens
carry `roles: ["Sage.ReadWrite"]` alongside the `Sage.Access` scope. SAGE accepts
either one, so this changes nothing about what a member can do.

Every gate in this procedure has the same three steps:
1. Look for the assignment.
2. Assign the group if the assignment is absent.
3. Only then require assignment.

The order means the gate never engages before its allowlist exists, and the
lookup keeps a re-run from re-posting an assignment that already exists. The
lookup reads the group's own assignments: `az rest` returns one page, and the
access group holds only a handful of assignments, where a resource may hold
many.

```bash
EXISTING="$(az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/groups/${PROVISIONING_GROUP_ID}/appRoleAssignments" \
  --query "value[?resourceId=='${SAGE_SP_ID}' && appRoleId=='${SAGE_READWRITE_ROLE_ID}'].id" \
  -o tsv)"
if [ -z "$EXISTING" ]; then
  az rest --method POST \
    --url "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" \
    --headers 'Content-Type=application/json' \
    --body "{
      \"principalId\": \"${PROVISIONING_GROUP_ID}\",
      \"resourceId\": \"${SAGE_SP_ID}\",
      \"appRoleId\": \"${SAGE_READWRITE_ROLE_ID}\"
    }"
fi

az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_SP_ID}" \
  --headers 'Content-Type=application/json' \
  --body '{"appRoleAssignmentRequired": true}'
```

Before engaging the gate, the codified script warns on standard error when no
application principal holds `Sage.ReadWrite` on the resource. The warning is
expected on a fresh tenant, where the deploy identity is granted after this
bootstrap. On an existing tenant it means CI would lose access.

The resource gate does not affect the CI deploy identity. It reaches SAGE
app-only, through its own `Sage.ReadWrite` assignment (see
[`azure-deployment.md`](azure-deployment.md)), and that assignment is what lets
it keep minting tokens.

**Applying the gate to an existing tenant.** On a tenant provisioned before the
resource gate existed, re-run the codified script as an interactive directory
admin with the same `BFF_HOSTNAME`, `MCP_CLIENT_REDIRECT_URI` and
`SAGE_PUBLIC_HOSTNAME` and `ENTRA_APP_SUFFIX` it was first run with. Retain any
explicit `PROVISIONING_GROUP_NAME` override as well. It reuses the live scope and role
ids, finds the existing client assignments, adds the resource assignment,
requires assignment on the resource, and switches `Sage.Access` to
admin-consent-only. It keeps every redirect URI already registered on the two
clients (see [Redirect URIs on a re-run](#redirect-uris-on-a-re-run)), so
loopbacks a desktop MCP client registered since the first run survive. Before the re-run, confirm that the deploy identity holds
its `Sage.ReadWrite` assignment, or CI preflight can no longer obtain a token.

### Provisioning users

Onboarding and offboarding are **membership edits** on the provisioning group —
ongoing operational churn, distinct from the one-time, idempotent bootstrap
above. Do not re-run this procedure to provision a user: a bootstrap re-run
reconciles directory objects, it does not manage people. A single membership
edit is the whole of onboarding or offboarding — no code change, no
redeployment:

```bash
az ad group member add --group "${PROVISIONING_GROUP_NAME:-cas-sage-users}" --member-id <USER_OBJECT_ID>
az ad group member remove --group "${PROVISIONING_GROUP_NAME:-cas-sage-users}" --member-id <USER_OBJECT_ID>
```

Resolve `<USER_OBJECT_ID>` at run time, for example
`az ad user show --id <USER_PRINCIPAL_NAME> --query id -o tsv`.

## 3. CAS BFF confidential-client registration

Create (or reuse) the BFF application as a confidential client, with its redirect
URI templated to the cloud hostname. A new registration gets that single
callback. An existing one keeps the web redirect URIs it already holds and gains
the callback if it lacks it (see [Redirect URIs on a re-run](#redirect-uris-on-a-re-run)).

```bash
BFF_CALLBACK_URI="https://<BFF_HOSTNAME>/<AUTH_CALLBACK_PATH>"
BFF_APP_ID="$(az ad app list --filter "displayName eq '${BFF_APP_NAME}'" --query '[].appId' -o tsv)"
if [ -z "$BFF_APP_ID" ]; then
  BFF_APP_ID="$(az ad app create --display-name "${BFF_APP_NAME}" \
    --sign-in-audience AzureADMyOrg \
    --web-redirect-uris "$BFF_CALLBACK_URI" \
    --query appId -o tsv)"
else
  LIVE="$(az ad app show --id "$BFF_APP_ID" --query web.redirectUris -o tsv)" || exit 1
  BFF_REDIRECTS=()
  while IFS= read -r uri; do BFF_REDIRECTS+=("$uri"); done \
    <<<"$(printf '%s\n' "$LIVE" "$BFF_CALLBACK_URI" | awk 'NF && !seen[$0]++')"
  az ad app update --id "$BFF_APP_ID" --web-redirect-uris "${BFF_REDIRECTS[@]}"
fi
BFF_SP_ID="$(az ad sp list --filter "appId eq '${BFF_APP_ID}'" --query '[].id' -o tsv)"
if [ -z "$BFF_SP_ID" ]; then
  BFF_SP_ID="$(az ad sp create --id "$BFF_APP_ID" --query id -o tsv)"
fi
```

Reconcile the BFF's `requiredResourceAccess` declaration and tenant-wide delegated
consent. The helper deduplicates permission `(id, type)` tuples by resource app ID
and preserves unrelated Scope/Role declarations. It then reads every page of
client-filtered `oauth2PermissionGrants`, selecting the exact client **service
principal object ID**, resource service principal object ID,
`consentType=AllPrincipals` and null `principalId` relationship.

```bash
BFF_OBJECT_ID="$(az ad app show --id "$BFF_APP_ID" --query id -o tsv)"
python3 deploy/bootstrap/entra-reconcile.py permission "$BFF_OBJECT_ID" "$BFF_SP_ID" \
  "$SAGE_APP_ID" "$SAGE_SP_ID" "$ACCESS_SCOPE_ID" Sage.Access
```

An existing grant keeps its ID and other scopes; duplicate scope words are
removed. A missing grant is created once and verified by readback. Principal
consent grants and unrelated client/resource grants are preserved. The helper
does not broadly admin-consent extra declarations, create direct user app-role
assignments, or remove existing assignments. Multiple matching AllPrincipals
grants stop the run for operator diagnosis.

The BFF's authorization-code sign-in and its delegated SAGE token acquisition
require it to authenticate as a confidential client — it presents its credential
when it redeems the authorization code and whenever it refreshes the token —
which means a client secret or certificate. Custody of that credential (Key Vault
plus a managed identity) is handled by the secrets capability of the cloud
profile, not by this registration step — do **not** store a secret in the repo.

Gate the BFF's own sign-in on the single provisioning group (CAS-ADR-044). The
steps are the same as the SAGE resource gate in §2: look for the assignment,
assign the group to the BFF's default-access role if it is absent, then require
app-role assignment. The order means the gate never engages before its allowlist
exists.

```bash
EXISTING="$(az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/groups/${PROVISIONING_GROUP_ID}/appRoleAssignments" \
  --query "value[?resourceId=='${BFF_SP_ID}' && appRoleId=='<default-access app role id>'].id" \
  -o tsv)"
if [ -z "$EXISTING" ]; then
  az rest --method POST \
    --url "https://graph.microsoft.com/v1.0/servicePrincipals/${BFF_SP_ID}/appRoleAssignedTo" \
    --headers 'Content-Type=application/json' \
    --body "{
      \"principalId\": \"${PROVISIONING_GROUP_ID}\",
      \"resourceId\": \"${BFF_SP_ID}\",
      \"appRoleId\": \"<default-access app role id>\"
    }"
fi

az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/${BFF_SP_ID}" \
  --headers 'Content-Type=application/json' \
  --body '{"appRoleAssignmentRequired": true}'
```

The gate fails closed on a fresh tenant: until the provisioning group has at
least one member, this switch refuses every sign-in, including the operator's —
populate initial membership as part of the same bootstrap sitting (see
*Provisioning users* in §2 above).

## 4. Public MCP client registration (auth-code + PKCE, no secret)

Create (or reuse) the MCP client as a **public client**: authorization-code +
PKCE, no client secret. This is the app id the DCR-compatibility facade's
`/register` operation echoes back to a standards-default MCP client, since Entra
offers no real Dynamic Client Registration (RFC 7591) — see the facade's own
design notes for how the discovery-and-registration leg is intercepted while
`authorize`/`token` stay pointed at Entra's real endpoints.

```bash
# One argument per <MCP_CLIENT_REDIRECT_URI> entry, then the desktop loopback.
MCP_REQUIRED_REDIRECTS=("<MCP_CLIENT_REDIRECT_URI entry>" "http://localhost/callback")
MCP_CLIENT_APP_ID="$(az ad app list --filter "displayName eq '${MCP_CLIENT_APP_NAME}'" \
  --query '[].appId' -o tsv)"
if [ -z "$MCP_CLIENT_APP_ID" ]; then
  MCP_CLIENT_APP_ID="$(az ad app create --display-name "${MCP_CLIENT_APP_NAME}" \
    --sign-in-audience AzureADMyOrg \
    --public-client-redirect-uris "${MCP_REQUIRED_REDIRECTS[@]}" \
    --query appId -o tsv)"
else
  LIVE="$(az ad app show --id "$MCP_CLIENT_APP_ID" --query publicClient.redirectUris -o tsv)" \
    || exit 1
  MCP_REDIRECTS=()
  while IFS= read -r uri; do MCP_REDIRECTS+=("$uri"); done \
    <<<"$(printf '%s\n' "$LIVE" "${MCP_REQUIRED_REDIRECTS[@]}" | awk 'NF && !seen[$0]++')"
  az ad app update --id "$MCP_CLIENT_APP_ID" \
    --public-client-redirect-uris "${MCP_REDIRECTS[@]}"
fi
MCP_CLIENT_SP_ID="$(az ad sp list --filter "appId eq '${MCP_CLIENT_APP_ID}'" \
  --query '[].id' -o tsv)"
if [ -z "$MCP_CLIENT_SP_ID" ]; then
  MCP_CLIENT_SP_ID="$(az ad sp create --id "$MCP_CLIENT_APP_ID" --query id -o tsv)"
fi
```

`--public-client-redirect-uris` registers the public-client redirect-uri
platform — never `--web-redirect-uris`, which implies a confidential client that
would need a secret the PKCE flow does not use. The required set is each
`<MCP_CLIENT_REDIRECT_URI>` entry plus the `http://localhost/callback` loopback a
browser-context desktop client uses for its auth-code/PKCE callback. A new
registration gets exactly that set. An existing one keeps every redirect URI it
holds, such as the `http://127.0.0.1:<callback_port>/callback/<id>` loopbacks a
desktop client registers (one per callback path; see below), and gains any required URI it lacks (see
[Redirect URIs on a re-run](#redirect-uris-on-a-re-run)).

On a live tenant, the public-client redirect URIs hold the hosted client's
callback (for claude.ai, `https://claude.ai/api/mcp/auth_callback`). They also
hold **one loopback callback per configured Codex server**, of the form
`http://127.0.0.1:<callback_port>/callback/<id>`. Entra ignores the port of a
loopback redirect URI but matches its path exactly, so each Codex server entry
(`/mcp` and `/mcp_maint` count separately) needs its own registered path. That
path is the `callback_url` pinned in the Codex configuration. These entries are
added by hand, not by this bootstrap. A re-run keeps them, because it writes
back the union of the live set and the required set. A full-set write of only
the required URIs would drop them, and every Codex sign-in would then fail with
`AADSTS50011`. Registering one is the additive procedure in
[Changing the base domain](custom-domains-dns.md#changing-the-base-domain).

Grant the same delegated `Sage.Access` scope the BFF holds, and additionally grant
`offline_access` so Entra issues this public client a **refresh token**. Without
`offline_access`, Entra's v2 endpoint mints an access token only; once it expires
(a 60–90 min default lifetime) the client has no way to renew the session but a
fresh `/authorize` round trip, which is why an idle MCP connection re-authorizes
every hour or two instead of persisting. `offline_access` is a Microsoft Graph
delegated permission — not a scope on the SAGE resource server — so it is granted
against Graph's first-party service principal. Resolve Graph's app id and the
`offline_access` scope id at run time rather than pasting the well-known GUIDs, the
same no-literal discipline used for the all-zero role sentinel below.

Consent must be verified independently for **both** Sage.Access and offline_access.
The previous broad admin-consent command returned success without a required
grant during smoke testing; exit status alone is not completion evidence.
Use the same targeted reconciliation as the BFF:

```bash
MCP_OBJECT_ID="$(az ad app show --id "$MCP_CLIENT_APP_ID" --query id -o tsv)"
python3 deploy/bootstrap/entra-reconcile.py permission "$MCP_OBJECT_ID" "$MCP_CLIENT_SP_ID" \
  "$SAGE_APP_ID" "$SAGE_SP_ID" "$ACCESS_SCOPE_ID" Sage.Access

GRAPH_SP_ID="$(az ad sp list --filter "displayName eq 'Microsoft Graph'" --query '[].id' -o tsv)"
GRAPH_APP_ID="$(az ad sp show --id "$GRAPH_SP_ID" --query appId -o tsv)"
OFFLINE_ACCESS_SCOPE_ID="$(az ad sp show --id "$GRAPH_SP_ID" \
  --query "oauth2PermissionScopes[?value=='offline_access'].id" -o tsv)"
python3 deploy/bootstrap/entra-reconcile.py permission "$MCP_OBJECT_ID" "$MCP_CLIENT_SP_ID" \
  "$GRAPH_APP_ID" "$GRAPH_SP_ID" "$OFFLINE_ACCESS_SCOPE_ID" offline_access
```

The Graph registration is read only. The grant belongs to the disposable or
production client explicitly selected by the operator, with Graph as its resource.
A grant readback establishes directory consent, not successful PKCE, refresh-token
issuance, BFF sign-in or its delegated SAGE token. Verify those flows separately against a deployment.

Finally, gate the client's own sign-in on the single provisioning group
(CAS-ADR-044), using the same steps and the same `appRoleAssignedTo` collection
as the BFF in §3, with the default-access role. The request shape (group as
principal, this service principal as resource) is the one the BFF gate already
uses on a live tenant.

```bash
EXISTING="$(az rest --method GET \
  --url "https://graph.microsoft.com/v1.0/groups/${PROVISIONING_GROUP_ID}/appRoleAssignments" \
  --query "value[?resourceId=='${MCP_CLIENT_SP_ID}' && appRoleId=='<default-access app role id>'].id" \
  -o tsv)"
if [ -z "$EXISTING" ]; then
  az rest --method POST \
    --url "https://graph.microsoft.com/v1.0/servicePrincipals/${MCP_CLIENT_SP_ID}/appRoleAssignedTo" \
    --headers 'Content-Type=application/json' \
    --body "{
      \"principalId\": \"${PROVISIONING_GROUP_ID}\",
      \"resourceId\": \"${MCP_CLIENT_SP_ID}\",
      \"appRoleId\": \"<default-access app role id>\"
    }"
fi

az rest --method PATCH \
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/${MCP_CLIENT_SP_ID}" \
  --headers 'Content-Type=application/json' \
  --body '{"appRoleAssignmentRequired": true}'
```

The `appRoleId` here is the well-known all-zero Microsoft Graph sentinel used to
assign a principal to an application's default access when the application
defines no custom app roles; the codified script builds it from repeated `0`s
rather than a literal so the durable script carries no GUID-shaped literal.

## Redirect URIs on a re-run

`--public-client-redirect-uris` and `--web-redirect-uris` each replace the whole
redirect-URI collection of their platform; Entra has no add-one form. Passing
only the URIs the bootstrap requires would therefore delete every URI registered
since, including loopbacks that desktop MCP clients rely on. So, on an existing
registration, the script reads the live set first and writes back the union: the
URIs already registered, in their current order, then each required URI that is
missing. A re-run adds and never removes. If the live set cannot be read, the run
stops rather than writing the required URIs alone. The script reads the whole
platform object and requires a `redirectUris` list in it, which Graph reports
even when it is empty. A query path that matches nothing exits 0 with no
output, so reading the list directly could not tell a mistyped or renamed field
from an empty platform.

The §3 and §4 command blocks are fragments of the codified script and show the
read in its simpler list form. Their `|| exit 1` ends the run on a failed read,
as the script does. Run them as a script, not pasted into an interactive shell.

One consequence is that a superseded URI stays registered. After `BFF_HOSTNAME`
moves from the default ingress FQDN to the custom domain, for example, the old
callback stays on the selected BFF registration until it is removed.

### Removing a redirect URI deliberately

Removal is an explicit operator step, never a side effect of a re-run. Read the
current set, drop the URI, write back the full remaining set with the same flag,
and read it back. The guards make it safe to paste into an interactive shell:
nothing is written unless the read succeeded and at least one URI remains.

```bash
APP_ID="<application id>"                     # $BFF_APP_ID or $MCP_CLIENT_APP_ID
FIELD="web.redirectUris"                      # publicClient.redirectUris for the MCP client
FLAG="--web-redirect-uris"                    # --public-client-redirect-uris for the MCP client
REMOVE="https://<old BFF hostname>/<AUTH_CALLBACK_PATH>"

if CURRENT="$(az ad app show --id "$APP_ID" --query "$FIELD" -o tsv)" && [ -n "$CURRENT" ]; then
  KEEP=()
  while IFS= read -r uri; do
    if [ -n "$uri" ] && [ "$uri" != "$REMOVE" ]; then KEEP+=("$uri"); fi
  done <<<"$CURRENT"
  if [ "${#KEEP[@]}" -gt 0 ]; then
    az ad app update --id "$APP_ID" "$FLAG" "${KEEP[@]}"
    az ad app show --id "$APP_ID" --query "$FIELD" -o tsv
  else
    echo "Removing it would leave the platform empty; nothing was changed." >&2
  fi
else
  echo "Could not read $FIELD (failed, or the field is absent); nothing was changed." >&2
fi
```

Do not remove a URI the bootstrap requires: the next re-run adds it back. Do not
leave a platform empty; to retire a client, delete its registration instead.

## Uniform authorization across surfaces

SAGE is a **single** OAuth resource server with one application ID URI
(`api://<SAGE_APP_ID>`) and **one issuer** for the tenant. Every surface — REST
and MCP alike — validates the **same** Entra-issued token against that one
audience and that one issuer, so authorization is **uniform** across surfaces.
There is a **single issuer**: a token minted for the resource server is honored
identically on the REST and MCP surfaces, and the delegated user identity carried
by the BFF's delegated SAGE token reaches SAGE on every path. Who may obtain such a
token is settled before any surface sees it, at the resource's group gate (§2).

## What this procedure does NOT do

These are deliberately separate changes, named here as capabilities:

- **Validating the token inside SAGE.** The resource-server enforcement that
  honors the Entra JWT uniformly across REST and MCP is SAGE-side code.
- **The BFF login flow.** Interactive OIDC sign-in, delegated SAGE token acquisition,
  proxy-header handling, and externalized session state are BFF-side code.
- **The APIM edge.** The facade's JWT policy and the MCP discovery handshake are
  provisioned with the API-management module.
- **The binding record.** Adding the auth line to the `cloud` profile's roster in
  the *SAGE Deployment Profile Bindings* steering document is done with the
  profile-definition change.
- **Secret custody.** The BFF's confidential-client secret or certificate is
  loaded from Key Vault via a managed identity by the secrets capability.
- **The concrete hostname.** `<BFF_HOSTNAME>` is fixed when the container ingress
  and the custom domain are provisioned.
