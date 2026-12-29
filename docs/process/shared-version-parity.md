# Shared-component version parity — the mechanics

The rule this implements, the classification that decides what it applies to, and the
upgrade choreography are **not** stated here. They are the *CAS Version Parity Discipline*
steering document in the cas vault (`doc_type=steering_document`), which is authoritative:
where a component exists in more than one profile and its version is a free choice, hold it
identical across every environment and gate the identity; where it cannot be identical, make
the difference explicit and tested. That document also classifies which differences are
parity candidates and which are the profile switch working as designed, and it explains why
those differences are out of scope.

This file carries only what is specific to this repository: where the declaration lives, how
each consumer reaches it, and the one hazard that constrains how a value can be moved.

## The declaration

[`versions.json`](../../versions.json) at the repository root, holding the Postgres majors,
the pgvector release, the Python version and the Node major.

JSON rather than the YAML this repository prefers for human-edited configuration: Bicep can
read JSON and text at compile time and has no YAML loader, and the manifest is read by four
toolchains, so the one inflexible consumer picks the format. Repo root rather than `infra/`
because the workstation must not read cloud IaC to learn what to install.

uv is the exception. Its declaration is the `FROM ghcr.io/astral-sh/uv:<version>@sha256:…`
line of [`Dockerfile`](../../Dockerfile). Dependabot proposes a uv release almost weekly, it
can edit that line, and it cannot edit `versions.json`. A declaration in the manifest would
fail every one of those pull requests at the parity gate until someone added the matching
edit by hand. See [the uv version](#the-uv-version).

## Readers and gated restatements

The steering document's enforcement layer 1 holds that an *ungated* restatement is the
defect: a consumer that cannot read a file is not forbidden, it is required to be gated, and
a site in neither class is the drift the discipline exists to prevent. The tables below are
this repository's classification of every site into one class or the other.

| Reads the declaration | Mechanism |
|---|---|
| `infra/modules/postgres.bicep`, `infra/modules/postgres-bootstrap.bicep`, replacement templates and migration driver | `loadJsonContent` at compile time |
| `ci.yml`, `build-images.yml`, `dependabot-triage.yml`, `ruleset-drift.yml`, `abstraction-model-drift.yml`, `security.yml`, `dependency-audit.yml`, `image-cooldown.yml`, `ingest-performance.yml` | a `versions` prelude job's outputs |
| the test suite | `tests/helpers/versions.py` |
| every `setup-uv` step in those workflows, for the uv version | the same prelude job, which reads the tag from `Dockerfile` |

A prelude job rather than a step because a service container's `image` resolves before any
step in its own job runs, so it cannot read a value a sibling step computed — but it can read
`needs.<job>.outputs`. The `python-version` and `node-version` pins go through the same
outputs, so there is one mechanism rather than two.

| Restates it, and is gated | Why it cannot read |
|---|---|
| `Dockerfile`, `Dockerfile.bff` `FROM` lines | A `FROM` line takes no file input, and the readable tag must stay on it ahead of the digest for Dependabot's `docker` ecosystem to parse it. |
| `Dockerfile.bff` uv `FROM` line, held to `Dockerfile`'s | As above. |
| `pyproject.toml` — `requires-python`, `[tool.ruff] target-version` | Static TOML; no interpolation. |
| `requirements/security/*/pyproject.toml` — `requires-python` | Static TOML; no interpolation. An exact `==X.Y.*` rather than a floor, so each tool lock resolves only for the interpreter the workflows install it on. |
| the Postgres runbooks, `README.md`, `CLAUDE.md`, the Dependabot `@types/node` note | Prose. |

`tests/infra/test_shared_version_parity.py` and `tests/infra/test_frontend_node_version.py`
are enforcement layer 2, holding every restating site to the declaration. Each check proves
it located its site before comparing, so a parser that silently matched nothing cannot pass.

Layer 3 is the deploy preflight's `postgres_major` check, which reads the live server's major
from the Azure control plane through `deploy/postgres-version-probe.sh` — a control-plane
read, because the server integrates privately into a delegated subnet and is not reachable
from a runner. Layer 4 is `tests/infra/test_workstation_postgres_major.py`, which fails under
CI, where the service container's tag is derived from the declaration so a mismatch means the
derivation did not take effect, and warns on a workstation, where the server is the
developer's own and the steering document permits the workstation to lag.
`tests/infra/test_workstation_pgvector_version.py` does the same for the pgvector release.

## The uv version

The tag on `Dockerfile`'s uv line is the uv version the image builds with and the one every
workflow runner installs. `setup-uv` installs the latest release when it is given no version
or an empty one, so the prelude's read fails the job unless exactly one line pins a full
release by digest. The workstation's own uv is not held to it.

A release inside the Dependabot cooldown fails the `image-cooldown` job, however the line was
edited. That job checks the image by its digest and, when the version changes, the release by
its tag, because a tag edited without its digest would move the runners and leave the image
where it was. The `cooldown-exception` label covers both. The job is not a required check.

## The pgvector release

`postgres.pgvector` names the release of the `vector` extension. The CI service images carry
it in their tag (`pgvector/pgvector:<release>-pg<major>`) rather than following the bare
major tag, which moves to each new release. The parity gate rejects a bare major tag.
Tests that start their own server use programs installed on the runner at the declared
major, with the extension files copied out of the service container.

The deployed server is the constraint: Azure Database for PostgreSQL ships the pgvector
releases it supports through its own maintenance, and a server cannot install another. So the
declaration follows the release the deployed server runs, and moves only after Azure ships the
next one. The control plane does not report the installed extension release, so layer 3 has
no check for it. Instead, every deploy's in-VNet bootstrap job reports, without gating, the
installed and library releases against the declaration (see the
[bootstrap runbook](postgres-entra-bootstrap.md#pgvector-version-report)). Confirm the
server's release from that report, Azure's maintenance notes, or
`SELECT default_version FROM pg_available_extensions WHERE name = 'vector'` on the server,
before moving the declaration. That reads the installed library; `pg_extension.extversion`
is per database and stays at its old value until `ALTER EXTENSION vector UPDATE`. A
database follows a pgvector bump through a deploy with the `update_pgvector_extension` input
set (see [updating the pgvector extension](postgres-entra-bootstrap.md#updating-the-pgvector-extension)).
A workstation builds the declared release from source (see the local runtime runbook); layer 4
reports a library that differs.

## PostgreSQL serving baseline and retained migration

`postgres.deploy_major` and `postgres.dev_major` are both 17. The full PostgreSQL
17 test job supplies the storage coverage; there is no separate deploy-floor job.
Its former required context must be removed from the live ruleset in the same
landing window as the workflow and captured ruleset change. Preserve every other
required context, especially `versions`, and read back the live ruleset afterward.

The two baseline keys describe deployment and development intent; equality is gated.
Changing either for another upgrade requires a separately reviewed migration design.
Changing `dev_major` alone must never change the major of a serving generation.

`postgres.migration.source_major` and `postgres.migration.target_major` retain the
fixed 16-to-17 migration contract. The accepted nonempty serving generation uses
that target major, while new empty-generation deployments use `deploy_major`.
Persistent generation selection and the `serving:<generation>` fence prevent an
ordinary deployment from returning to the original server name, and the deploy
guard independently refuses an empty generation once one has served. Neither baseline
convergence nor a development-major bump permits clearing that fence.

The replacement template, migration job and driver read the fixed migration
contract, rather than interpreting today's serving major as yesterday's source.
The runtime client must cover the baseline and both retained migration endpoints.
See [cloud recovery](postgres-cloud-recovery.md) for acceptance and recovery limits.
