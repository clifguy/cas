# CAS project policy

Selected procedure.

## Responsibilities

The selected profile uses the shared v3 operation vocabulary without project-name
dispatch. Each of kickoff, commit, review-pr, disposition, converge-review, merge,
push and pull-request receives this required supplement. Resolve again in the
intended worktree at each operation boundary. Read every required selected
procedure and retain its byte identity.
Missing or conflicting authority blocks only its dependent operation, with the
unresolved path/responsibility reported. Never turn required into optional to pass.

Shared procedures own sequencing, evidence, candidate identity and authorization.
CAS owns its worktree/environment rules, checks, release classification, review
records and ticket conventions. Preserve the complete canonical
`.claude/skills/cas-code-review/SKILL.md` and its `.agents` pointer and metadata.
Only commit and review-pr replace shared review with that canonical procedure;
coordination and mechanical merge retain shared review responsibilities and consume
CAS review records as supplements. Additional checks never replace review.

## Phase selection

Use current Astra on Codex and current Opus on Claude Code. Follow the verified
bundle's `project-policy/references/model-defaults.md` and actual host adapter.
Run `project-policy/scripts/select_reviewer.py` with input v3 for the work at
hand on entry, when work changes, before dispatch and on resume.

| Phase | Role | CAS effort | Work |
|---|---|---|---|
| `planning` | development | High | Architecture, planning and author plan checks |
| `independent_review` | review | High | Independent plan checks and code review |
| `nonconvergence_diagnosis` | development | High | [Diagnosis before repair](review-records.md#diagnosis-before-repair) |
| `implementation` | development | Medium | Implementation, tests, ordinary repairs and direct author self-checks |
| `disposition` | development | Medium | Ordinary assessment of findings and choice of remedies |
| `mechanical` | development | Medium | Prescribed merge steps, fixed checks and housekeeping |

Apply the table as `phase_overrides` over the effective role settings, retaining
the selected model. Honor explicit owner changes within their scope and duration.
Reconcile conflicts before proceeding. Keep reviewers in the review role through
their checks. For other nested work restore the enclosing selection on return.

Verify current release, account support and actual session or dispatch controls.
Use `requested_settings`. Keep the selector input, output and sources. Hand off
the candidate, phase, role, both override sources and scopes, requested and
observed settings separately (unknown where hidden), controls and pending work.
On resume check the original grant, current policy and host again. Stop affected
work if a required switch cannot be enforced or an exposed mismatch remains.
Identify the supported session or scoped owner decision needed. Never silently
substitute a setting or change global preferences.

Apply `project-policy/policies/review.md#joint-feasibility` during planning and
any existing independent plan check. Trace acceptance through the design, tests
and consumers in a single execution per shared constraint, including failures
and recovery. Bring conflicting requirements to the owner with evidence before
committing to a design. This adds no review pass and leaves canonical CAS code
review in force.

## Work and authorization

Planning and execution use separate contexts. Plans bind test-first cases,
discriminating mutations, setup-removal probes, downstream gates and a concrete
publication sequence. Existing approval carries through ordinary implementation
and review repairs within that scope. Review uses a fresh context without author
history and reports actual available model/effort separately from requests.

Read the live CAS Invocation Authority before consequential operations. Its
authorization is independent of profile resolution: resolving push/pull-request
does not authorize publication. A source-only approval cannot authorize activation,
global installation, service writes, release/tag, production smoke, deployment,
merge or ticket closure. Each owner action keeps its named initiation boundary.

### Standing SAGE access

For authorized CAS work, this policy independently authorizes the following
operations through the verified SAGE skill. Match both deployment and vault
against live inventory. Explicit task restrictions take precedence.

- Test vaults. Read and write within local `test` and hosted `cloud_validation` only.
  No other development or test vault inherits access by name.
- Read production vaults on either deployment. The only production write target
  is local `cas`. Before each write, tell the owner what will change in local
  `cas`. Proceed without waiting for a reply.

This grants access within the task. It never initiates work or substitutes for
a separate owner decision on ticket closure, merge, deployment, production smoke
tests or vault deletion. Keep host approvals, vault rules and the ban on direct
storage writes intact. Cohorts carry this scope through their verified launch
grants as described in [the cohort procedure](operations/cohort.md).

## Required dependencies

The profile binds [checks](checks.md), [release](release.md),
[review records](review-records.md), [publication](publication.md) and the existing
[ticket procedure](ticket-procedures.md) where consumed. Procedure selection is
not proof that an external capability is installed or compatible. Before a step
uses ticketing, Azure review or a specialized operation, resolve its actual skill,
live provider, current policy and supported interface. A missing dependency stops
that step, not unrelated local work. Keep the existing working transfer procedure
until its separately verified replacement is adopted. New personal SAGE consumer
packages follow the explicit build and cutover binding in
[workflow distribution](distribution/README.md); this source selection does not
replace an existing installation.

Ticketing, Azure and specialized delivery remain sibling responsibilities; their
interfaces are recorded in the selected repository guide and
[distribution declaration](distribution/README.md). The complete candidate package
delivers shared triage/smoke routers and CAS specialized entry points; external
services and live authority still require current verification. In particular, a file naming
an Azure review cannot count as running it. Conditional model and Azure gates use
the exact candidate, including both rename endpoints and authorized new paths.

## Approved candidate decisions

The owner approved expanded substantive-review coverage, the shared three-round
ceiling and revised disposition-only D4. These rules took effect with the
coordinated authority transition and govern all CAS work under this profile.
Within that ceiling, CAS replaces the shared stopping decisions with its own
stopping rule in [review records](review-records.md), the governing
statement of when another review round runs.

## Evidence boundary

The map and independent roster under `proposed/` bind obligations to source
revision/section, target procedures and acceptance cases. They are coverage
evidence, not resolver inputs or a substitute for observed agent decisions.
Validate against the selected compatible shared source's coverage validator and
actual resolver in disposable repositories. Record exact cross-repository
revisions, command results, source hashes, limitations and restored mutations.
Disposable installed acceptance and rollback do not establish live adoption.
Primary installation and live activation remain a later owner-authorized operation.
