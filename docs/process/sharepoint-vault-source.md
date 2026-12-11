# SharePoint document-store vault-source binding — operator runbook

The cloud deployment profile persists each vault's configuration declaration to a
Microsoft 365 SharePoint document library over the Microsoft Graph API, reached
under the SAGE workload's managed identity (CAS-ADR-043). This is the durable
vault-source seam for the stateless cloud compute: with it in place, a cloud
vault survives a container restart or a new revision, where the local container
filesystem does not.

This runbook is the one-time, hand-run procedure that grants the SAGE managed
identity the **least-privilege, site-scoped** Microsoft Graph permission and
resolves the site and library coordinates the deployment needs. It is the
shippable, reviewable record of the grant even though the directory objects are
created against the tenant by hand. The infrastructure-as-code carries only the
non-secret coordinates (`sharepointSiteId`, `sharepointDriveId`,
`vaultSourceRootPath`), threaded into the SAGE cloud config by the container-apps
module.

**Codified as [`deploy/bootstrap/seed-vault-source.sh`](../../deploy/bootstrap/seed-vault-source.sh).** That script is the executable substance of this procedure (CAS Cloud Deployment Discipline, Principle 3); this runbook documents it.

## Why a runbook, not Bicep

The Microsoft Graph application-permission grant — the `Sites.Selected`
application role assigned to the SAGE identity's service principal, and the
per-site permission that scopes it to one site — is a Microsoft Graph directory
operation, not an Azure Resource Manager role assignment. Azure RBAC role
assignments are declarable in Bicep; Graph app-role assignments are not, in the
resource providers this deployment uses. The **Microsoft Graph Bicep extension**
(`Microsoft.Graph/appRoleAssignedTo`) was considered and **not adopted**: it is a
preview provider, this repository configures no Graph Bicep extension, and
introducing it would put the authoritative `az bicep build` CI gate at risk. So
the grant is a scripted `az` / Microsoft Graph procedure, mirroring the existing
`entra-app-registrations.md` and `key-vault-secrets.md` runbooks.

## Least privilege

`Sites.Selected` grants **no** site access on its own — unlike the tenant-wide
`Sites.ReadWrite.All`, which is never granted here. Access is conferred only by
the explicit per-site permission in step 3, scoped to the **single site** that
hosts the vault tree. SAGE remains the sole writer of the vault tree (CAS-ADR-043);
the grant confers write access to no other site and to no other identity.

## Privilege required

These are Microsoft Graph directory and SharePoint operations, distinct from the
Azure RBAC the deploy identity holds (`azure-deployment.md`):

- **The `Sites.Selected` app-role assignment (step 2) is itself the admin
  consent** for that application permission — assigning the app role to the
  identity's service principal *is* granting it. There is no separate
  delegated-consent step; `entra-app-registrations.md` reconciles delegated
  scopes separately through `oauth2PermissionGrants`. The POST to
  `servicePrincipals/.../appRoleAssignments` therefore requires a directory role
  that can consent to application permissions: **Privileged Role
  Administrator**, **Application Administrator**, or **Global Administrator**.
- **The per-site permission (step 3) and the seed upload (step 4)** call the
  site's permissions and its drive through Microsoft Graph. Listing or creating a
  site's application permissions requires a delegated token carrying
  **`Sites.FullControl.All`**. Microsoft documents the delegated call as also
  requiring the signed-in user to hold an administrator role: **SharePoint
  Administrator** or higher (Global Administrator also qualifies). Site
  ownership or membership alone does not meet that requirement.
- **That token cannot come from the Azure CLI's client.** `az rest` signs Graph
  calls with the CLI's own first-party client, which Microsoft preauthorizes for
  a fixed set of Graph scopes that does not include `Sites.FullControl.All`. A
  request for that scope on it fails with `AADSTS65002`, so `az login --scope`
  cannot produce one. Steps 3 and 4 therefore use a token minted by
  [`deploy/bootstrap/graph_sites_token.py`](../../deploy/bootstrap/graph_sites_token.py)
  through Microsoft Graph PowerShell's public client, which accepts the scope
  on request. Microsoft marks `Sites.FullControl.All` as requiring admin
  consent, so the first sign-in must be approved by a role that can grant it:
  **Global Administrator**, **Privileged Role Administrator**, **Cloud
  Application Administrator** or **Application Administrator**. That role
  either signs in itself or grants the consent beforehand. The consent persists
  as a delegated permission grant to *Microsoft Graph Command Line Tools* in
  Entra ID; to revoke it afterwards, remove the grant from that enterprise
  application. The
  helper refuses a token that lacks the scope, and the commands read it from a
  private file, so it never appears on a command line.

Run these while that elevated access is in hand; the grant then persists with
the managed identity and needs no standing elevation afterward.

## Prerequisites

- The SAGE user-assigned managed identity exists (the identity module is
  deployed). Resolve its service-principal object id and its client id into shell
  variables from the deployment outputs — they are tenant coordinates resolved at
  run time, never written into this runbook.
- A SharePoint site and a document library within it that will hold the vault
  tree. Record the site hostname, the server-relative site path, and the library
  display name as shell variables.

Each lookup below must return exactly one value. Stop if one returns nothing
or several -- and stop on any failed command -- rather than carrying an empty or
ambiguous id into a grant. [`deploy/bootstrap/seed-vault-source.sh`](../../deploy/bootstrap/seed-vault-source.sh)
is the executable form of this runbook and enforces exactly that.

```bash
# Resolve identity coordinates at run time (no GUID is baked into this runbook).
SAGE_MI_CLIENT_ID="$(az identity show -g "${RG}" -n "${SAGE_IDENTITY_NAME}" --query clientId -o tsv)"
SAGE_MI_SP_ID="$(az ad sp list --filter "appId eq '${SAGE_MI_CLIENT_ID}'" --query '[].id' -o tsv)"

# The Microsoft Graph service principal, selected by its exact display name
# rather than by its well-known app id, so no identifier literal lives in this
# file. An exact `eq` filter, not `--display-name`: that flag matches by prefix,
# so any principal whose name starts with "Microsoft Graph" would also match.
GRAPH_SP_ID="$(az ad sp list --filter "displayName eq 'Microsoft Graph'" --query '[].id' -o tsv)"
SITES_SELECTED_ROLE_ID="$(az ad sp show --id "${GRAPH_SP_ID}" \
  --query "appRoles[?value=='Sites.Selected'].id" -o tsv)"
```

Mint the `Sites.FullControl.All` token for steps 3 and 4, signed in as a
SharePoint Administrator (or higher) once the scope has been consented (see
"Privilege required"), and keep it in a private file for `az` to
read. Run from the repository root with its environment installed (`uv sync`).
Add `--device-code` to sign in on another device when this machine has no
browser:

```bash
TENANT_ID="$(az account show --query tenantId -o tsv)"
GRAPH_SITES_TOKEN="$(.venv/bin/python deploy/bootstrap/graph_sites_token.py mint --tenant "${TENANT_ID}")"
graph_auth="$(mktemp)"
printf 'Bearer %s' "${GRAPH_SITES_TOKEN}" >"${graph_auth}"
```

`mktemp` creates the file readable only by you. Delete it when you finish
(`rm -f "${graph_auth}"`). The token expires within about an hour; mint a new
one if steps 3 and 4 run later than that.

## Steps

### 0. Create the SharePoint site and document library

Create (or designate) the SharePoint site and the document library within it
that will hold the vault tree, then record the coordinates the later steps
consume:

- Create a SharePoint site through the SharePoint admin center (or
  `https://<tenant>.sharepoint.com` → *Create site*). Record its hostname
  (`<tenant>.sharepoint.com`) and server-relative path (`/sites/<name>`) as
  `SITE_HOSTNAME` and `SITE_PATH`.
- In that site, create the **document library** that holds the vault tree (the
  default *Documents* library is acceptable). Record its display name as
  `LIBRARY_NAME`.

The library is the root of the vault tree; each vault lives at
`<vaultSourceRootPath>/<vault_id>/` within it (the `vaultSourceRootPath` default
is `vaults`). No vault folders are created here by hand beyond the seed in
step 4 — SAGE is the sole writer of the tree thereafter (CAS-ADR-043).

### 1. Resolve the SharePoint site and library coordinates

`SITE_PATH` is the server-relative path including its `/sites/` prefix, so it
follows the hostname's colon directly.

```bash
SITE_ID="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/sites/${SITE_HOSTNAME}:${SITE_PATH}" \
  --query id -o tsv)"
DRIVE_ID="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/sites/${SITE_ID}/drives" \
  --query "value[?name=='${LIBRARY_NAME}'].id" -o tsv)"
```

These are the values the deployment needs: set `sharepointSiteId = ${SITE_ID}`
and `sharepointDriveId = ${DRIVE_ID}` in `infra/main.bicepparam` (or pass them at
deploy time). `vaultSourceRootPath` defaults to `vaults`.

### 2. Grant the `Sites.Selected` application role to the SAGE identity

Look the assignment up first and post it only when absent, so a re-run never
posts it twice:

```bash
existing_role="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_MI_SP_ID}/appRoleAssignments" \
  --query "value[?resourceId=='${GRAPH_SP_ID}' && appRoleId=='${SITES_SELECTED_ROLE_ID}'].id" \
  -o tsv)"
if [ -z "${existing_role}" ]; then
  az rest --method POST \
    --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${SAGE_MI_SP_ID}/appRoleAssignments" \
    --body "{\"principalId\":\"${SAGE_MI_SP_ID}\",\"resourceId\":\"${GRAPH_SP_ID}\",\"appRoleId\":\"${SITES_SELECTED_ROLE_ID}\"}"
fi
```

### 3. Grant the per-site write permission, scoped to the single site

Check the site's existing permissions for a write grant to the SAGE identity
first, and post only when there is none. Both calls use the
`Sites.FullControl.All` token from the prerequisites:

```bash
existing_grant="$(az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/sites/${SITE_ID}/permissions" \
  --headers "Authorization=@${graph_auth}" \
  --query "value[?contains(grantedToIdentitiesV2[].application.id || \`[]\`, '${SAGE_MI_CLIENT_ID}') && contains(roles || \`[]\`, 'write')].id" \
  -o tsv)"
if [ -z "${existing_grant}" ]; then
  az rest --method POST \
    --uri "https://graph.microsoft.com/v1.0/sites/${SITE_ID}/permissions" \
    --headers "Authorization=@${graph_auth}" \
    --body "{\"roles\":[\"write\"],\"grantedToIdentities\":[{\"application\":{\"id\":\"${SAGE_MI_CLIENT_ID}\"}}]}"
fi
```

This is the step that actually confers access, and it confers it to exactly one
site. Repeat steps 1 and 3 per site only if the deployment ever hosts vault trees
on more than one site; the default is a single site.

### 4. Seed the validation vault's configuration

Provisioning a cloud vault is an act against the store (CAS-ADR-043): place a
schema-valid `vault_config.yaml` directly into the library at
`<vaultSourceRootPath>/<vault_id>/vault_config.yaml` by an authorized writer, so
the sole-writer posture holds and the declaration is canonical on first
discovery. The committed seed for the disposable `cloud_validation` vault is
[`deploy/test-vault/vault_config.yaml`](../../deploy/test-vault/vault_config.yaml);
its schema validity is gated by `tests/sage/test_cloud_test_vault_seed_config.py`.

```bash
az rest --method PUT \
  --uri "https://graph.microsoft.com/v1.0/drives/${DRIVE_ID}/root:/vaults/cloud_validation/vault_config.yaml:/content" \
  --headers "Authorization=@${graph_auth}" "Content-Type=text/yaml" \
  --body "@deploy/test-vault/vault_config.yaml"

# Confirm it landed:
az rest --method GET \
  --uri "https://graph.microsoft.com/v1.0/drives/${DRIVE_ID}/root:/vaults/cloud_validation/vault_config.yaml" \
  --headers "Authorization=@${graph_auth}" \
  --query name -o tsv
rm -f "${graph_auth}"
```

The `:/path:/content` upload creates the intermediate `vaults/cloud_validation/` folders
implicitly. No source-hash or chain-head provenance attaches to the config
declaration itself — provenance tracks ingested documents, not the vault config.
(The path above assumes the default `vaults` root; adjust if `vaultSourceRootPath`
is overridden.)

### 5. Deploy and verify

Deploy with the resolved coordinates (`sharepointSiteId = ${SITE_ID}`,
`sharepointDriveId = ${DRIVE_ID}`) so the SAGE config selects
`vault_source_backend: document_store`. At startup SAGE enumerates the library,
finds `vaults/cloud_validation/`, and loads its `vault_config.yaml` — the seeded vault is
discovered with no local vault root involved. Confirm:

- `list_vaults` includes `cloud_validation`, and `get_vault_config` returns its
  configuration.
- Restart (or roll a new revision of) the SAGE container app and confirm `cloud_validation`
  is rediscovered — the live proof that the vault survives the stateless
  compute's restart, read back from the document store rather than an ephemeral
  local root.

## 6. Live end-to-end validation

Step 5 proves the seeded vault is discovered and survives a restart. This step
proves the full source-byte path end to end against the deployed edge: a document
ingested through SAGE lands its bytes in the SharePoint library, reads back
through the vault-source port, passes the source-file integrity audit, survives a
container restart with no local copy, and — the inverse — that the site-scoped
grant actually rejects a site the identity was never granted. It is pure
validation: per the CAS-ADR-043 weakest-binding rule it adds no capability;
`deploy/sharepoint_validate.py` drives only endpoints that already exist.

Run it against the deployed `cloud_validation` vault — never a canonical vault. The driver is
standard-library only and phase-aware; it writes both probe documents' identity
and bytes to a state file between the two phases, so the restart happens in
between and the post-restart phase can re-deliver the same content to a container
that has forgotten everything but what the library holds.

**Authorized execution.** The authenticated edge is machine-to-machine
(CAS-ADR-043): only the OIDC-federated deploy identity can mint the token §6.1
needs, so this validation cannot run from a workstation. Its run home is the CI
harness `.github/workflows/sharepoint-validate.yml` — a `workflow_dispatch`
workflow scoped to a per-tenant GitHub Environment that mints the token as the
deploy identity and runs §6.1–§6.4 in one job (pre-restart, then a revision roll
and liveness wait, then post-restart). The steps below remain the authoritative
description of what each phase does; run them by hand only for an out-of-band
investigation. The least-privilege probe (§6.5) is **not** in the harness — it
needs an un-granted site and a throwaway config staged into the library — and
stays a manual step.

### 6.1 Prerequisites

```bash
# A bearer token for the SAGE edge (v2 issuer; same mint as the deploy preflight).
export AUTH_TOKEN="$(az account get-access-token \
  --scope "${SAGE_AUDIENCE}/.default" --query accessToken -o tsv)"
export SAGE_BASE_URL="https://${SAGE_FQDN}"           # the deployed SAGE host
export SP_VALIDATE_VAULT_ID=cloud_validation                      # the seeded validation vault
export SP_VALIDATE_STATE_FILE="$(mktemp -t spvalidate)"
export SP_VALIDATE_EXPECT_REWRITTEN=yes               # this tenant's store rewrites at rest
```

The `cloud_validation` vault must already be present (`list_vaults` includes
`cloud_validation`,
from step 5).

`SP_VALIDATE_EXPECT_REWRITTEN` is not optional decoration here. Several of the
provenance check's assertions only bite where the store actually rewrote, so a
run left at the `any` default would report `rewritten=no` and PASS against a
tenant whose store had stopped rewriting — the exact unenforced-but-green state
the expectation exists to prevent. Set it to `yes` for any tenant-backed vault;
`no` is right only for a filesystem-backed one. The commands below also pass
`--expect-rewritten yes` explicitly, so each block stands alone if copied out of
context.

### 6.2 Pre-restart — ingest, readback, provenance, audit

```bash
python3 deploy/sharepoint_validate.py --phase pre-restart --expect-rewritten yes
```

Expected: a final `result=pass`, with `check=ingest`, `check=readback`,
`check=provenance`, and `check=source_audit` all `status=PASS`.

`ingest` uploads **two** probe documents — one markdown, one `.docx` — whose bytes
are retained to the library as a side effect. The pair is deliberate: SharePoint
rewrites Office packages at rest and leaves other formats alone, so the two probes
carry the two different contracts that split at that line (CAS-ADR-043 point 6).

`readback` re-reads the **markdown** probe through the port and confirms the bytes
are byte-identical to what was ingested. It does not do this for the `.docx`
probe, and must not: retrieval returns the retained copy, which for a rewritten
package is legitimately not the file that was uploaded.

`provenance` carries the `.docx` probe's contract instead. It confirms the
record's `source_content_hash` is the digest of the bytes the driver *delivered*,
that a separate `stored_content_hash` is recorded, that it is the digest of what
the raw content endpoint actually serves (and so, where the store rewrote,
different from provenance), and that re-uploading the identical bytes is refused
as `duplicate_content` naming that same document.

Three of those only bite where the store actually rewrote, so the caller states
what it expects: `--expect-rewritten yes` against the tenant store, `no` for a
filesystem-backed vault, `any` — the default — to accept either. Without an
expectation a store that quietly stopped rewriting would keep every verdict green
while most of this check's value went away. Both the CI harness and the commands
in this section pass `yes`, and §6.1 exports `SP_VALIDATE_EXPECT_REWRITTEN` so an
ad-hoc invocation inherits it; the `any` default exists for a caller that genuinely
does not know its binding, not as a setting to leave alone.

**A digest divergence that is only timing.** `stored_content_hash` is captured
during the ingest, moments after the upload, and the audit compares a later
re-read against it. That assumes the store's rewrite has landed by the time SAGE
reads the copy back. If a tenant ever defers part of its post-upload processing,
a correct deployment would report `check=provenance status=FAIL
stored_not_retrieved_digest` — or the audit would report the `.docx` probe
`hash_mismatch` — with nothing actually wrong. The tell is that a re-run against
the same document passes: real corruption does not settle. Before treating either
as a fault, re-read the document and re-run the phase; if it clears, the finding
is a timing artifact and worth a ticket against the ingest-time capture rather
than an investigation of the store.

`source_audit` runs `verify_vault_source_files` (`POST
.../maintenance/verify-source-files`, `check_hashes=true`, `document_ids` set to the
two probe ids) and confirms **both probes**
are healthy — present, not a link, inside the source tree, and hashing to what the
record expects. It is scoped to this run's probes: the validation vault
accumulates the residue of every previous run, and a whole-vault verdict would
hand the check a permanent red over a document it neither created nor can repair.

**Residue costs the check nothing.** The scope bounds the work as well as the
verdict: the audit consults the library for the two named probes alone, so each
phase costs two metadata reads and two streamed downloads however many documents
earlier runs left behind. Residue is carried rather than purged — each run still
adds two documents permanently, since the API has no document delete route — but
it no longer lengthens this check. An audit that runs long is therefore a fact
about the store, not about the vault's size.

A `result=fail` here means the bytes never reached the library, came back altered,
or the two digests are no longer telling the truth about each other — stop and
investigate before restarting.

Where the investigation finds a retained copy that something other than SAGE
overwrote, `restore_vault_source_file` (`POST
.../maintenance/restore-source-file`) writes the original bytes back at the path the
document record already names. It needs those bytes from you — SAGE keeps no
second copy — and it refuses rather than repairing if the file handed to it is
not the one the document was ingested from. Re-ingesting is not a substitute: it
homes the document at a second path and leaves the damaged copy in place.

### 6.3 Restart the SAGE container

Roll a new revision so the next phase runs against a freshly-started container
whose ephemeral root holds no source files:

```bash
az containerapp revision restart \
  --name "$SAGE_CONTAINER_APP" --resource-group "$RESOURCE_GROUP" \
  --revision "$ACTIVE_REVISION"        # the current active revision name
```

Wait for the new revision to be ready before running the next phase — SAGE loads
its embedding model at startup, so a cold container can take well over the
driver's per-request timeout to answer. Poll the unauthenticated liveness probe
until it is green:

```bash
until curl -fsS "${SAGE_BASE_URL}/health" >/dev/null; do sleep 5; done
```

Because the new revision starts with no local copy of any source, step 6.4
succeeding is the live proof the bytes are served from the document store rather
than a leftover local file.

### 6.4 Post-restart — rediscover, readback, provenance, audit

```bash
python3 deploy/sharepoint_validate.py --phase post-restart --expect-rewritten yes
```

Expected: a final `result=pass`, with `check=rediscover`, `check=readback`,
`check=provenance`, and `check=source_audit` all `status=PASS` — the vault
reloaded its configuration from the library, and both probes' bytes are re-read,
re-checked and re-audited from the document store. The `provenance` check earns
its keep twice here: the digests it reads survived the restart on the record, and
its re-delivery proves the fresh container still recognises the content as
already held rather than landing a second copy. To confirm the post-restart
chunk-repair re-projection stages through the port (not a local file), tail the
SAGE container log while a document is first re-read and look for the
port-mediated staging path; running `recompute_pipeline` on a probe document id
is an explicit way to trigger it.

### 6.5 Least-privilege probe — an un-granted site is rejected

Deferred from the CI harness (it needs an un-granted site and a throwaway config
staged into the library); run it manually.

The `Sites.Selected` grant (step 3) is scoped to one site. Prove the scope is
real: point a throwaway vault config at a site the SAGE identity was never granted
and confirm SAGE cannot reach it.

```bash
# A SharePoint site the SAGE identity holds NO per-site permission on.
export UNGRANTED_SITE_ID=...           # resolved at run time; never committed
```

Seed a disposable `vault_config.yaml` whose `document_store.site_id` is
`$UNGRANTED_SITE_ID` (under any throwaway vault id), roll a revision, and confirm:

- The throwaway vault is **absent** from `list_vaults` / `GET /sage_vaults`.
- The SAGE container log shows a Microsoft Graph `403 Forbidden` for that site at
  discovery.

Expected: absent + `403`. A `200` (the vault loads from `$UNGRANTED_SITE_ID`)
means the identity reaches an un-granted site — the site-scoping is broken; stop
and revoke. Remove the throwaway vault config afterwards.

### 6.6 Record the run

Capture the `result=pass` verdict lines from 6.2 and 6.4, together with the
least-privilege outcome from 6.5, as the validation evidence.

## Caller-local files against the cloud-hosted vault

The byte-moving path tools (`ingest_document` / `bulk_ingest_document` with
absolute sources, `get_document` / `read_projection` with `write_to_path`)
work against a cloud-hosted vault through the transfer channel (CAS-ADR-042):
when the server cannot read or write the caller's filesystem, the call returns
a structured transfer recipe carrying a short-lived one-time token, the
caller's environment moves the raw bytes against the token-gated `/upload` or
`/download/{transfer_id}` endpoints on the edge, and (for uploads) the same
tool is called back with the token to complete the ingest. The MCP call shape
is identical to the co-located deployment; only where the bytes physically
move differs, below the tool contract.

Uploaded bytes are retained through the vault's configured source store
(CAS-ADR-043) — the `document_store` binding from this runbook — so the
transfer channel and the SharePoint vault-source binding compose rather than
compete: the channel moves bytes between the caller and the server, the
binding persists them durably.

### Request-size ceilings

Measured on 2026-12-11 against `https://sage.resurrection.church`, running
build `3.10.9+4a5adcc`, in the validation vault. Every probe carried random
bytes and was refused or left unredeemed, so no document was created.

| Path | Body | Result |
|---|---|---|
| `POST /sage_vaults/{vault_id}/documents:batch` (multipart) | 1, 8, 32, 64, 100, 128 and 256 MiB | Every body crossed the edge in full and reached the application, which answered `400 invalid_batch_metadata` (the probe's deliberate refusal). |
| `PUT /upload` (transfer channel) | 104,857,600 bytes (100 MiB) | `201`, with the size and SHA-256 of the staged bytes. |
| `PUT /upload` (transfer channel) | 104,857,601 bytes | `413 transfer_content_too_large`, `detail.max_bytes` 104857600, after the full body was sent. |

Neither APIM nor the Container Apps ingress refused a request body at any
size probed, up to 256 MiB. The binding ceiling is the application's own
transfer ceiling, `SAGE_MAX_TRANSFER_BYTES`, which defaults to 100 MiB. Each
upload recipe advertises it as `max_bytes`. A caller-local file larger than
that is refused on the transfer channel, though the multipart batch route
accepts it. Recordings reach that size quickly: two or three minutes of
1080p phone video exceed it. Raise the setting on the deployment before large
recordings are ingested through the transfer channel. Re-measure after a
change to APIM policy or ingress configuration.

`list_directory` remains server-local: directory discovery only means
something on the machine that can see the files, so a cloud deployment
refuses it and the caller enumerates its own filesystem locally. The inline
read modes (`get_document(include_content=true)`, `read_projection` inline,
`read_section`, `search`) work identically over any transport.

## Rotation and teardown

The grant follows the managed identity: deleting the SAGE identity removes the
service principal and with it the app-role assignment. To revoke access to a site
without deleting the identity, remove the per-site permission (the inverse of
step 3) — the `Sites.Selected` role alone then grants nothing. Deleting a site
permission needs the same `Sites.FullControl.All` token as step 3; pass it the
same way (`--headers "Authorization=@${graph_auth}"`).
