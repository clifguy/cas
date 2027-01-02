# SAGE container image

SAGE is a reusable, frontend-agnostic infra server (CAS-ADR-042). The
`Dockerfile` at the repository root packages the SAGE Core API process
(`python -m sage`) as a minimized, non-root Linux image for the cloud profile.
The image is application-agnostic: it carries no frontend SPA, and MLX (the only
Apple-Silicon dependency) is excluded — the cloud profile uses the hosted
abstraction provider. The Nomic CPU embedder and the Postgres adapters are
cross-platform and ship in the image, with the Nomic weights baked in so the
runtime loads them with no HuggingFace egress. The runtime layer also installs
the PostgreSQL client (`pg_dump`), pinned to the Flexible Server major
(`infra/modules/postgres.bicep`): the in-VNet maintenance job runs this image,
and its whole-vault teardown takes a `pg_dump` schema snapshot before destroying
anything, so an older or absent client would fail the snapshot and abort the
teardown.

## Build

The build is repo-less (`.git` is excluded), so the runtime version and build
identity come from build args — pass the real release version
(`MAJOR.MINOR.PATCH`) and the commit short SHA. Derive the version on the host
from `sage.build_info.RELEASE_VERSION`, the single source the running
container, CI, and the OpenAPI contract all share (PATCH is the commit distance
since the last `vMAJOR.MINOR.0` tag — a bare `git describe --abbrev=0` reports
only the tag floor and bakes the wrong version):

```sh
docker build \
  --build-arg SAGE_BUILD_VERSION="$(.venv/bin/python -c 'from sage import build_info as b; print(b.RELEASE_VERSION)')" \
  --build-arg SAGE_BUILD_IDENTITY="$(git rev-parse --short=7 HEAD)" \
  -t cas-sage .
```

The image is architecture-agnostic at the Dockerfile level; the production
target is `linux/amd64`. On Apple Silicon, add `--platform linux/amd64` to build
the production architecture under emulation (slower), or omit it to build a
native `arm64` image for a quick local boot check.

## Run

With no extra configuration the container boots on the baked **smoke-minimal**
config (`deploy/sage.config.container.yaml`: stub abstraction, and zero vaults
discovered so the Postgres storage binding never opens a connection)
— enough to start cleanly and answer the health check with no external
services:

```sh
docker run --rm -p 127.0.0.1:8000:8000 cas-sage \
  --host 0.0.0.0 --port 8000 --allow-unauthenticated-network
curl -s http://localhost:8000/health        # {"status":"ok","version":"<MAJOR.MINOR.PATCH>"}
```

The process binds `0.0.0.0:8000` (non-loopback) so a platform ingress can reach
it; map the platform's ingress target port to `8000`. The smoke-minimal config
authenticates no one, so the image's own command refuses that bind and exits;
the arguments above replace the command and opt in explicitly. Even then the
server answers only requests addressed to a loopback host (`localhost`,
`127.0.0.1`, `[::1]`) that do not come from another site. That check reads
request headers and does not authenticate the client, so publish the port on
the host's loopback interface as shown. A configuration with authentication
enabled needs no opt-in and has no such restriction.

## Configure for a cloud deployment

Override the baked config by pointing `SAGE_CONFIG_PATH` at a stack config that
selects the cloud profile (`profile: cloud`) and binds the cloud providers. The
cloud profile resolves its secrets — the hosted abstraction key and the Postgres
credential — from Key Vault and the Entra-only Postgres endpoint via the
container's managed identity, so **no secret value is passed through the
environment**; the image only needs the vault URI and the managed-identity
client id at runtime (`AZURE_CLIENT_ID` selects the user-assigned identity).

```sh
docker run -p 8000:8000 \
  -e SAGE_CONFIG_PATH=/etc/sage/config.cloud.yaml \
  -e SAGE_KEY_VAULT_URI=https://<vault>.vault.azure.net/ \
  -e AZURE_CLIENT_ID=<sage-managed-identity-client-id> \
  -v /path/to/config.cloud.yaml:/etc/sage/config.cloud.yaml:ro \
  cas-sage
```

A `SAGE_CONFIG_PATH` that names a missing file fails loud at startup (it does
not silently fall back to defaults). The cloud `config.cloud.yaml` sets
`profile: cloud`, `storage_backend: postgres` (plus the `postgres` connection
block, host/user/sslmode), `abstraction.provider: anthropic` (plus a Claude
model id) or `foundry` (plus the model id, `foundry_resource` and
`max_input_tokens`; it signs in by managed identity and needs no key) and an `auth` block with `enabled: true` — the cloud profile refuses to
start without one. See the config schema at `docs/fs/sage/sage_core_config.schema.json`.
A missing or unreadable secret fails closed with a clear error rather than
booting a half-configured stack.

> A `profile: local` container run takes the env-secret path instead —
> `ANTHROPIC_API_KEY` and `SAGE_PG_PASSWORD` in the environment — the same as the
> on-box developer setup. The managed-identity path above is specific to the
> cloud profile.

## Runtime environment

| Variable | Purpose | Default in image |
|---|---|---|
| `SAGE_BUILD_VERSION` | Baked release version reported by a `.git`-less image | build arg |
| `SAGE_BUILD_IDENTITY` | Baked git short SHA reported by a `.git`-less image | build arg |
| `SAGE_CONFIG_PATH` | Stack-config source (overrides the packaged default) | the baked smoke-minimal config |
| `SAGE_VAULT_ROOT` | Vault discovery root (filesystem binding only) | `/var/lib/sage/vaults` |
| `SAGE_KEY_VAULT_URI` | Key Vault data-plane URI the cloud profile reads secrets from | unset |
| `AZURE_CLIENT_ID` | Client id of the managed identity the cloud profile authenticates with | unset |
| `ANTHROPIC_API_KEY` | Hosted abstraction provider key — `local`-profile env path only | unset |
| `SAGE_PG_PASSWORD` | Postgres password for a TCP endpoint — `local`-profile env path only | unset |
| `HF_HUB_OFFLINE` / `TRANSFORMERS_OFFLINE` | Force offline model loading (weights are baked) | `1` |

> `SAGE_VAULT_ROOT` is the local vault tree the **filesystem** vault-source
> binding reads and writes for retained files (CAS-ADR-043). The cloud profile
> uses `vault_source_backend: document_store` to persist retained source files
> in a SharePoint document library over Microsoft Graph. Vault configuration
> is stored in PostgreSQL. See
> `docs/process/sharepoint-vault-source.md`.

## Health check

The image defines a `HEALTHCHECK` that probes `GET /health` on the loopback
interface inside the container. `/health` is a constant, store-free liveness
probe returning `{"status": "ok", "version": "<release>"}`; it answers before
vaults finish loading and while a backing store is unreachable.

## Smoke test

`deploy/smoke.sh` builds the image and runs the boot/health, offline-embedder,
non-root, and no-MLX checks. It requires Docker:

```sh
bash deploy/smoke.sh 1.0.41        # version arg is baked as SAGE_BUILD_VERSION
```

The script also auto-computes the live checkout's build identity (short SHA,
with a `-dirty` suffix for uncommitted tracked changes) and bakes it as
`SAGE_BUILD_IDENTITY` — no separate positional argument needed.

The same checks run as an opt-in, Docker-gated pytest module:

```sh
SAGE_TEST_DOCKER=1 .venv/bin/python -m pytest tests/deploy/test_container_smoke.py -q
```

CI builds this image on every push to `main` or `v4` and merge-group entry, and
on a pull request that changes the image recipe or the embedding trial's surface, and
runs the smoke tests above against it, via the reusable
[`build-images`](../../.github/workflows/build-images.yml) workflow. The push to
a tenant registry happens on the deploy pipeline's call to that same workflow;
see [Container images and the ACR push](azure-deployment.md#container-images-and-the-acr-push).

The images' operating-system packages are scanned daily, at every deploy, and in
CI when a Dockerfile or the scan itself changes. The embedding trial runs daily
and in CI when a change touches what it measures.
