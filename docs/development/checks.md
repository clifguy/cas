# CAS checks procedure

Selected procedure.

Use the intended worktree's guide and locked environment, not imports from another
checkout. Provision with `uv sync --locked --extra test --extra mlx --extra dev --extra ocr`;
invoke `.venv/bin/python`. Preserve the disposable database harness and explicit TCP
SAGE_TEST_PG_DSN; never point tests at live vault storage. Real Qwen tests are relevant
only to adapter changes and run serially under their documented opt-in.

Before planning tests, trace CI and hooks to invoked scripts, not only tests/:
`.github/workflows/ci.yml` invokes substrate_changes.
Read relevant invariants and allowlists without editing unrelated exceptions. A downstream invariant with no allowlist matters too.
Pair defect cases with controls; remove each distinct setup block and mutate actual
protected behavior to show the expected failure, then restore exactly. Prose checks
need observed disposable decisions/effects; string presence proves retention only.

Apply the canonical `.claude/skills/cas-code-review/SKILL.md` to the complete candidate,
visiting every section it lists. Retain that binding; do not relocate its content here.
Azure surfaces additionally require the existing Azure review. Run applicable Ruff,
pre-commit, instruction-pointer/public-posture checks, owning-package TypeScript lint
and build, schema/model and shared-version parity, and the required CI checks.
Documentation-only candidates use source/decision validation and relevant repository
checks; no production smoke or unrelated real-model run is implied.

Record applicability as well as results: skipped hooks are not acceptance. Selectively
stage authorized paths and both rename endpoints; preserve unrelated dirty work.
If hooks change the candidate, inspect the change, revalidate affected behavior and
refresh candidate identity. Required forge checks must cover the exact final head;
record CI merge-tree identity where the forge tests a synthesized merge. A green
different-head run or unavailable forge query is not a pass.

## Conditional dependency gates

Evaluate the complete candidate file set, including both sides of a rename and
authorized new files. The Azure binding selects infrastructure and deployment
trees, workflow candidates, Bicep files, Dockerfiles and the build-context ignore
file, Python and npm dependency/image inputs, the stack-configuration schema the
images carry, the shared version manifest the templates load, container entry
modules, maintenance job modules and PostgreSQL bootstrap helpers. Two kinds of image input are left to the semantic trigger below,
because they change with ordinary work and would select the review for much of it:
the API specifications, which the SAGE image reads at startup for published prose
and for which operations accept a request body, and application source that the
Dockerfiles copy as whole directories, including the frontend build configuration
under `app/`. The source conformance test compares the binding with every file the
Dockerfiles copy individually and with the CI `image` filter, and names its
exemptions. Trace each Dockerfile entrypoint and infrastructure job command to the
executable source, including helper modules, when revising this inventory. The
source conformance test enumerates the current literal Python module commands;
alternate command forms require explicit coverage rather than a silent skip.
Workflow and bootstrap-helper selection is conservative: the Azure procedure
determines whether the candidate actually reaches a deployment surface.
Resolve and execute the existing Azure deploy-review skill
against that same candidate. If
the required skill is unavailable, report the matching operation blocked; the
presence of this supplement is not an Azure review. An ordinary documentation
candidate does not select that binding.

A path inventory cannot detect every deployment-relevant change inside an
otherwise ordinary source file. Every invocation of this general checks procedure
must also inspect the complete candidate diff for startup, bootstrap, identity,
database-grant/connection and image-input changes, including new runtime imports
or system-binary dependencies. If one is present, run the required Azure review even when
the conditional path binding was not selected. Record both the semantic trigger
and the dependency's availability; missing capability blocks that dependent step.
Do not claim path selection alone proves complete Azure applicability.

The real-model binding selects `sage/adapters/abstraction_qwen3.py` and
`sage/adapters/embedding_nomic.py`. Resolve the worktree's documented runtime and
run its opt-in adapter tier serially with `SAGE_TEST_REAL_MODELS=1`; check no
competing model run is active. A rename out of either path still selects the gate.
Missing weights, runtime or required capability is blocked validation, never a
successful skip. Fixture tests validate selection without loading real weights.

## What to run locally

CI's pull-request run is the full-suite gate, and its `test` check is required.
Before pushing, run the tests for the touched files and the repository-wide gates:
`tests/*.py`, `tests/infra`, and the conformance and coverage gates under
`tests/sage`. When a deploy shell script changes, also run `tests/deploy`: CI runs
on Linux only, so macOS's Bash 3.2 and a newer ShellCheck are exercised nowhere else.
Run the full suite locally before landing a cohort and after a rebase that needed
conflict resolution.

A focused run does not replace the exact-head forge result. Nothing compares the
set of tests that run before and after a change, so a review also looks for a
deleted test module and a test newly placed behind an opt-in.
