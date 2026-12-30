# Evaluating a hosted vault

A hosted vault's database has no public address, and its evaluation evidence belongs
in the organization's environment. This procedure runs the
[private evaluation](private-evaluation.md) inside the hosting network as a job you
start by hand. The job copies a vault into a temporary database in its own container,
runs one approved evaluation, stores the evidence in a private blob container and
stops. The copy and the run's log disappear with the container.

[`infra/evaluation.bicep`](../../infra/evaluation.bicep) declares the job, its
identity, a private endpoint to the storage account and a private DNS zone. An
ordinary deployment creates none of them.

## 1. What the job may do

| Resource | Access |
|---|---|
| Evidence container | Read and write blobs. The runner only creates them. It never replaces or deletes one |
| Registry | Pull images |
| Each vault you grant | Read the five tables an evaluation copies |
| Any other Azure resource or vault | None |

The Azure role on the container also permits deletion, which no built-in role
separates from writing. Turn on versioning and soft delete for the account.

Every vault's evidence is in one container, and the job can read all of it. Use a
separate account and deployment where one vault's evidence must be kept from
another's.

## 2. Before you start

- Deploy the hosting environment from a release that has the `private-endpoints`
  subnet and the `grant_evaluation_reader` maintenance command.
- Have a storage account that refuses public access, with a private container, in a
  resource group of its own. This template goes into the same group.
- Set these names in your shell:

```bash
ENVIRONMENT_NAME="prod"
HOSTING_GROUP="rg-cas-${ENVIRONMENT_NAME}"
EVALUATION_GROUP="<group holding the evidence account>"
STORAGE_ACCOUNT="<evidence account>"
CONTAINER="<evidence container>"
ACR_NAME="<hosting registry>"
LOCATION="<region of the hosting network>"
JOB="job-sage-eval-${ENVIRONMENT_NAME}"
LOGIN="id-sage-eval-${ENVIRONMENT_NAME}"
```

## 3. Build the image

```bash
az acr login --name "$ACR_NAME"
docker buildx build --platform linux/amd64 --target evaluation --provenance=false \
  --build-arg EVALUATION_REFRESH="$(date -u +%F)" \
  --build-arg SAGE_BUILD_IDENTITY="$(git rev-parse --short HEAD)" \
  --tag "$ACR_NAME.azurecr.io/sage-evaluation:$(git rev-parse --short HEAD)" \
  --push --metadata-file image.json .
DIGEST="$(jq -r '."containerimage.digest"' image.json)"
```

The build stops if the PostgreSQL archive no longer carries the pgvector release in
`versions.json`. The deployment workflow does not build or scan this image.

### Add the reranking model

The image does not hold the model that
[reordering results](private-evaluation.md#13-reorder-results-with-a-model) needs. A
run that asks for it fails before copying anything. To use it, build a second image on
the first, which adds about 600 MB, and deploy that one's digest instead:

```bash
docker buildx build --platform linux/amd64 --provenance=false \
  --tag "$ACR_NAME.azurecr.io/sage-evaluation:$(git rev-parse --short HEAD)-rerank" \
  --push --metadata-file image.json - <<EOF
FROM $ACR_NAME.azurecr.io/sage-evaluation@$DIGEST
RUN HF_HUB_OFFLINE=0 python -c "from huggingface_hub import snapshot_download; snapshot_download('cross-encoder/ettin-reranker-150m-v1', revision='025501c4e0f9bbeb4c5b198318e0089ff061cc14', ignore_patterns=['onnx/*', 'openvino/*'])"
EOF
DIGEST="$(jq -r '."containerimage.digest"' image.json)"
```

## 4. Deploy the template

Preview it, read the changes, then repeat the command with `create` in place of
`what-if`:

```bash
az deployment group what-if --resource-group "$EVALUATION_GROUP" \
  --template-file infra/evaluation.bicep \
  --parameters environmentName="$ENVIRONMENT_NAME" hostingResourceGroup="$HOSTING_GROUP" \
    location="$LOCATION" acrName="$ACR_NAME" evaluationDigest="$DIGEST" \
    storageAccountName="$STORAGE_ACCOUNT" containerName="$CONTAINER"
```

The new DNS zone answers for every blob name that has a private endpoint, including
ones that belong to other accounts. Its link falls back to public DNS for names it
does not hold. Do not remove that setting: image pulls can depend on it.

## 5. Give the job its database login

The bootstrap job creates the login and grants it nothing. This setting stays on that
job until the next deployment. Leaving it there is harmless.

```bash
az containerapp job update --resource-group "$HOSTING_GROUP" \
  --name "job-pg-bootstrap-${ENVIRONMENT_NAME}" \
  --set-env-vars "EVALUATION_DB_ROLE=$LOGIN"
az containerapp job start --resource-group "$HOSTING_GROUP" \
  --name "job-pg-bootstrap-${ENVIRONMENT_NAME}"
```

Then dispatch the maintenance workflow for each vault. Choose
`grant_evaluation_reader`, name the vault, put the login in `target` and retype the
vault in `confirm`. The form also requires a `reason`, which these commands do not use.
Run it once with `apply` off, then with it on. It is refused if the login belongs to
another role or can change anything in the database.

A vault rebuilt or restored after the grant needs it again.

## 6. Store the inputs

Write and approve the inputs as in
[sections 3 and 4 of the private evaluation guide](private-evaluation.md#3-write-the-inputs),
with these source settings:

| Field | Value |
|---|---|
| `host` | The database server's full name |
| `port`, `database` | `5432`, and the hosted database's name |
| `user` | The login from §5 |
| `sslmode` | `require` |
| `postgres_bin` | `/usr/lib/postgresql/17/bin`, using the major in `versions.json` |

Do not write a `password` file. The job signs in with its own identity.

Upload the three files to `<vault>/inputs/<name>/`. `<name>` uses lowercase letters,
digits and hyphens. The account refuses public access, so allow your own address for
as long as the upload takes. You need a blob data role on the container.

```bash
az storage account update --name "$STORAGE_ACCOUNT" --resource-group "$EVALUATION_GROUP" \
  --default-action Deny --public-network-access Enabled
az storage account network-rule add --account-name "$STORAGE_ACCOUNT" \
  --resource-group "$EVALUATION_GROUP" --ip-address "<your public address>"
for FILE in settings.json queries.json approval.json; do
  az storage blob upload --auth-mode login --account-name "$STORAGE_ACCOUNT" \
    --container-name "$CONTAINER" --name "<vault>/inputs/<name>/$FILE" --file "$FILE"
done
```

Close it again when you finish, here and after §8:

```bash
az storage account network-rule remove --account-name "$STORAGE_ACCOUNT" \
  --resource-group "$EVALUATION_GROUP" --ip-address "<your public address>"
az storage account update --name "$STORAGE_ACCOUNT" --resource-group "$EVALUATION_GROUP" \
  --public-network-access Disabled
```

## 7. Run

Name the inputs on the job, then start it. Run one at a time: the next start uses
whatever name was set last.

```bash
az containerapp job update --resource-group "$EVALUATION_GROUP" --name "$JOB" \
  --set-env-vars "EVALUATION_INPUT=<vault>/<name>"
az containerapp job start --resource-group "$EVALUATION_GROUP" --name "$JOB"
```

Start with a few documents, outside busy hours. The run holds one database snapshot
open until it ends, which delays the cleanup of old rows in every vault on that
server. Watch the server's memory.

The first run must also confirm what no test can: that the storage name resolves to
the private address, that the image is pulled, that the login works, and that the copy
fits. The container has 8 GiB of temporary disk for the copied database and its
indexes, and a small shared-memory area that a parallel index build can exhaust.

The job's log shows only fixed sentences. The evidence of a failed run gives the types
and code locations of its errors. The database server's own messages are lost with the
container, so if the server itself stops, the evidence does not say why.

An evaluation still running about ten minutes before the job's time limit is stopped.
Its evidence is stored as interrupted, or as abandoned if it had to be killed. The
limit is six hours unless you deploy the template with another `timeoutSeconds`. The
ten minutes are counted from the start of the evaluation. If the platform also counts
the time it takes to pull the image, less remains, so note that time on the first run.

Reordering results with a model uses the job's four processors and shares its 8 GiB of
memory with the database copy. Its speed there has not been measured. Before a whole
vault, run at least `depth` documents, including some of the longest, and read
`peak_memory_mib`, as
[section 13 of the private evaluation guide](private-evaluation.md#13-reorder-results-with-a-model)
describes. To estimate the model's time, check that each query has `depth` entries in
`read`, then multiply its `seconds` by the number of queries. Allow for the copy and the
searches as well, and check that the run fits the time limit.

## 8. Read the evidence

Evidence is stored under `<vault>/runs/<execution>/`:

| Path | Contents |
|---|---|
| `job.json` | The input, the outcome, the build, and a digest of every stored file. Written last |
| `<run>/` | The run as [section 5 of the private evaluation guide](private-evaluation.md#5-run-and-verify) describes it, without `diagnostics.log` |

The evidence is private. It holds the approved inputs in full: the queries with any
answers they quote, the database address and login, and the reviewer's name. It also
holds document ids and hashes and, for some experiments, the headings of matching
passages. `ranking-variants` keeps document ids, scores and settings, but no headings. If it
reorders results, it also keeps each text's length in tokens, but not the text.
`diagnostics.log` is left out because a database error in it can quote a copied row.
`failed.json` gives the types and code locations of the errors instead.

A run that was refused before it began has only `job.json`. An execution without
`job.json` is not evidence: it was cut off, could not write to the container, or never
started because the job's settings or input name were wrong. The job's log says which,
except when it was cut off.

To check a run, download `<run>/` into the `runs` directory of a private output
directory and use `verify`. It refuses files that others could read, so run
`umask 077` in that shell before creating the directory and downloading.

## 9. Retention

Nothing is deleted on a schedule. Agree a period with the organization, then delete
older folders or add a lifecycle rule to the account. Versioning and soft delete keep
deleted evidence for the period set on the account.

## 10. Withdraw access or remove everything

Dispatch `revoke_evaluation_reader` for each vault, with the same inputs as the grant. It
fails if the login can still read the vault some other way.

To remove the whole stack, revoke every vault first. Then delete the job, the private
endpoint, the DNS zone's link, the zone and the identity from the evaluation group.
Also delete the identity's `AcrPull` assignment on the registry and its role on the
container, which outlive it. Keep the evidence account. The database login remains
but nothing can sign in as it. Before you deploy the template again under the same
name, an administrator must drop that login. It belongs to the deleted identity, and the
bootstrap job keeps any login whose name already exists, so the new identity could not
sign in.
