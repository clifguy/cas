# Cohort templates

Templates for every file the [cohort procedure](../cohort.md) names. Copy a template, replace
each `<placeholder>`, and delete no section: write `none` where a section has nothing in it.
A filled file still containing `<` placeholders is not finished.

## cohort.md

```markdown
# Cohort <slug>

Status: <planning | launched | run complete | landed>
Cohort directory: <absolute path>
Base: `main` at <commit>, read <date>
Integration branch: `cohort/<slug>`

## Tickets

| Ticket | Title | Head document id | Version token | Acceptance summary (items met at the base marked, with evidence) |
|---|---|---|---|---|

Verification: <full per slice | T-0904 trial — eligibility, prior-use check and pairs by slice id>
Independent review of every slice is required for the trial.

## Slices

| Order | Slice | Tickets | Depends on | Brief | Promise (one line) |
|---|---|---|---|---|---|
| last | repair | <all> | every other slice | `briefs/repair.md` | Every carried finding is repaired, a ticket candidate or accepted. |

## File fences

| Slice | Non-test files it may change | Shared with |
|---|---|---|
| repair | every non-test file the cohort has changed | all |

## Raw feasibility inputs

<all shared requirements, acceptance criteria, assumptions, dependencies, proposed
design and source evidence across slices. Keep the author's assessment out of checker inputs.>

## Run settings

Cache root: <a path inside the host's writable roots, outside the repository>

## Gates selected

- Azure deploy review: <selected by path | selected by semantic trigger | not selected — why>
- Real-model tier: <selected | not selected>
- Release classification expected: <patch | minor> — <category>, or conditional on <decision id>
- Other: <none>

## In-flight work touching the fences

<branch or pull request — files — affected slice, or none>

## Deferred by the tickets

<findings or work the tickets themselves defer, with where each is recorded, or none>
```

## decisions.md

```markdown
# Owner decisions for cohort <slug>

Put to the owner on <date>, before launch. Briefs are written for the recommended answers.

| Id | Slice | Question | Recommendation | What you should know |
|---|---|---|---|---|

## Launch grants

| Grant | Question | Recommendation |
|---|---|---|
| publication | <what the run and the land phase may push, open and post> | <...> |
| review | <T-0904 trial with every slice reviewed, or ordinary slice review on/off, landing host, overrides and fallback scope> | CAS phase defaults, fresh slice reviewer when enabled, cross-model whole-change review |
| merge | May land merge once the pull request is ready_for_merge? | <granted / withheld> |
| halts | <the standing halts, and any added for this cohort> | <...> |
| worktrees | <run and land paths for each host the owner may choose, each set up with the workflow bundle, locked environment and cache root> | <...> |

Standing SAGE access for run and land comes from
`docs/development/project-policy.md#work-and-authorization`. Record any narrower
task limits in the publication grant before binding it.

## Residuals accepted in advance

<or none; base defects are recorded in the ledger, not ticketed during the run, and those
whose fix lies outside the slice's fence are also carried to the repair slice>

## Answers

<the owner's answers, verbatim, with the date; empty until answered>

## Cuts

<owner answers to a halt that cut remaining slices, copied verbatim with date and halt number;
none>
```

## briefs/<slice>.md

```markdown
# Slice <id>: <goal in one line>

Tickets: <ids>
Depends on: <slice ids, or none>

## Background

<what a reader new to this work needs, in a few paragraphs>

## Read first

<files and documents, with paths>

## Goal

## Promise

<the behavior a reader can check after the slice, stated as observable outcomes>

## Decisions this brief is written for

<decision ids from decisions.md, or none>

## What the slice changes

### 1. <change>

## File fence

<the non-test files this slice may change, each with the region allowed where only part of the
file may change; generated files and pins move freely>

## Non-goals

## Tests, written first

| Test | File | Red or control | Fails at the base because (red) / passes at the base because (control) |
|---|---|---|---|

## Mutations

| Test | Mutation | Expected failure |
|---|---|---|

## Gates before the slice is settled

<affected modules, adjacent callers and contracts, repository-wide checks and path gates>
<full suite here | first of a T-0904 pair — risk, reason and next slice id requiring full suite>

## Acceptance

<the ticket criteria this slice satisfies, quoted or cited>

## Unverified

<what the plan could not confirm at the base, or none>
```

## briefs/repair.md

The standing brief for the last slice. Copy it as it stands and fill in the placeholders.

```markdown
# Slice repair: settle every finding the cohort carried

Tickets: <all of the cohort's tickets>
Depends on: every other slice

## Goal

Give each finding listed as carried in `ledger.md` one outcome, by the repair-slice rules of the
cohort procedure's run phase. Start by listing them all, merging those with one cause.

## Promise

No carried finding is left without an outcome, and every repair to code has a test that fails
without it.

## File fence

Every non-test file the cohort has changed. Generated files and pins move freely.

## Non-goals

Findings that a review disposition declined or a ticket already defers. New searches for defects.

## Tests, written first

For each repair, one test, committed first, that fails at the head before that repair for the
defect's own reason. For a repair to text alone, no test.

## Gates before the slice is settled

<full suite on the final repair tree, repository-wide checks and every applicable path gate>

## Acceptance

The outcome table in the slice's ledger section covers every carried finding.
```

## worker.md

```markdown
# Worker rules for cohort <slug>

These rules and the grants in `launch.json` are the worker's instructions alongside the cohort procedure. The briefs are the
approved plan; the worker does not present a plan or wait for approval.

Apply `docs/development/project-policy.md#phase-selection` on entry, changes,
dispatch, return and resume. Follow diagnosis before repair in
`docs/development/review-records.md#diagnosis-before-repair`. Halt affected work
for unsupported required settings without a supported authorized alternative,
contradictory requirements or material redesign, including during repair sorting.
Record evidence in the ledger. Preserve counts and obtain owner approval for
each review round after three.

Within the verified `publication` grant, follow
`docs/development/project-policy.md#work-and-authorization` for SAGE and
`docs/development/review-records.md` for disposition. Announce each local `cas`
write to the owner before proceeding without a confirmation pause. Respect all
narrower task limits.

1. Base. Each slice starts at the previous slice's recorded head on `cohort/<slug>`.
2. Tests first. Commit the brief's tests, then show each red test fails at that head for the
   brief's stated reason and each control passes. An import or collection error does not count.
3. Fence. Non-test source changes stay inside the slice's fence.
4. Add nothing the brief or a decision does not name: a new lock, flag, retry, error code,
   table or column is a design mismatch (rule 6). In the repair slice, subject to the
   owner halts above, leave that finding unrepaired and give it an outcome instead.
5. Allowed without asking: modify an existing test (keep what it asserts; declare a removal);
   proceed past a minor brief-to-code mismatch and record it; fix a defect inside the fence and
   record it. Carry a defect outside the fence to the repair slice, which follows its own brief.
   Open no ticket.
6. Also stop for a required check that still fails and cannot be repaired within the slice's
   authority, a design mismatch with the plan, a decision reserved to the owner that
   decisions.md does not answer, an action outside the grants or, in the repair slice only,
   a defect this cohort introduced that the slice cannot repair, when it would otherwise be a
   ticket candidate. Put all of those in one halt, after the other findings have outcomes.
7. Not stops: cache or temp-file denial (use the cache root); a stale local tracking ref (fetch);
   a review that cannot be dispatched with the requested settings when the review grant names
   an applicable supported fallback (reselect and record it). CI does not run on `cohort/<slug>`; the gates below are
   the run's checks.
8. Gates: follow the cohort procedure and docs/development/checks.md on a throwaway database.
   At launch and on resume, stop for missing launch records, unanswered decisions or
   contradictions among the grant, decisions, plan, briefs and ledger. After a valid launch,
   use the full suite if coverage or checkpoint evidence is uncertain. Never start another
   slice with a failed check or pending review.
   <full per slice | T-0904 trial pairs and full checkpoints, including the repair slice>.
   <affected and adjacent tests, repository-wide gates, ruff, pre-commit, lint-imports,
   `uv lock --check`, the release classifier against the slice base, app lint/build/test when
   `app/` is touched, the Azure deploy review when selected, one mutation per new test>.
9. Commit subjects carry the slice id. Never rebase, squash, amend or force-push the
   integration branch.
10. Per-slice review: <on with fresh reviewer on host | off outside the trial>.
11. Never: write directly to vault storage, start or stop the SAGE server, edit permission settings,
    run deployment workflows, merge, or answer for the owner.
```

## launch.json

Shape and rules come from the shared phase contract, `project-policy/references/cohort-launch.md`.
The template is unfinished on purpose: the helper refuses it while `open_choices` lists a grant or
`ready` is `false`. The helper does not recognize a leftover `<placeholder>`, so before binding,
planning replaces every one from the owner's answers and checks that none remains. List a grant in
`open_choices` until the owner has decided it. List worktree paths for each host the owner may
choose. Copy the standing SAGE entry from project policy, narrowing or removing
permissions to match the decision sheet before computing the digest. No other
publication item restores a withheld permission.

```json
{
  "ready": false,
  "open_choices": [
    "publication",
    "review",
    "merge",
    "halts",
    "worktrees"
  ],
  "grants": {
    "publication": [
      "SAGE under docs/development/project-policy.md#work-and-authorization: read production on both deployments, read/write local `test` and hosted `cloud_validation`, write local `cas` after notice",
      "<one push creating cohort/<slug> at main <commit>>",
      "<pushes of cohort/<slug> by the run and, after the run has ended, by the land session>",
      "<per-slice review records: local only | posted where>",
      "<the draft landing pull request from cohort/<slug> to main, and its review and disposition comments>"
    ],
    "review": "<T-0904 trial with named slice pairs and fresh review of every slice | ordinary per-slice review on or off; slice review on the run's host; whole-change review with land started on <other host | same host, and why>; CAS phase defaults or explicit scoped overrides; supported fallback and scope or none>",
    "merge": false,
    "halts": [
      "a required check still fails and cannot be repaired within the slice's authority",
      "a design mismatch with the plan",
      "contradictory requirements or material redesign",
      "unsupported required settings without a supported authorized alternative",
      "owner approval required before each review round after three",
      "a decision reserved to the owner that decisions.md does not answer",
      "an action outside these grants",
      "a defect this cohort introduced that the repair slice cannot repair and ordinary use can reach with real harm"
    ],
    "worktrees": [
      "<run worktree on Claude Code, absolute path ending in cohort-<slug>>",
      "<land worktree on Claude Code, absolute path ending in cohort-<slug>-land>",
      "<run worktree on Codex, absolute path ending in cohort-<slug>>",
      "<land worktree on Codex, absolute path ending in cohort-<slug>-land>"
    ]
  }
}
```

## ledger.json

Written once, by planning, with the digest the helper's `digest` command returns for the finished
`launch.json`.

```json
{
  "launch_sha256": "<64 lowercase hexadecimal characters>"
}
```

## landing.md

```markdown
# Landing plan for cohort <slug>

Status: draft until the run completes
Stop point: <merged | ready_for_merge>, as the `merge` grant states. The verified launch file
governs where this plan differs from it.

Apply `docs/development/project-policy.md#phase-selection` on entry, changes,
dispatch, return and resume. Follow diagnosis before repair in
`docs/development/review-records.md#diagnosis-before-repair`. Halt affected work
for unsupported required settings without a supported authorized alternative,
contradictory requirements or material redesign, including during repair sorting.
Record evidence in the ledger. Preserve counts and obtain owner approval for
each review round after three.

Within the verified `publication` grant, follow
`docs/development/project-policy.md#work-and-authorization` for SAGE and
`docs/development/review-records.md` for disposition. Announce each local `cas`
write to the owner before proceeding without a confirmation pause. Respect all
narrower task limits.

## Facts to re-read before use

| Fact | Value at planning | Re-read from |
|---|---|---|
| Merge grant | <recommended> | `merge` in the verified launch file |

## Phases

1. Launch check: the owner typed `cohort land` for this directory; the helper verifies the pair;
   the digest equals the one the run recorded; run worker stopped (evidence) before the ledger
   is written.
2. Setup: run worktree detached; land worktree on
   `cohort/<slug>`, bundle provisioned, policy resolved.
3. Preflight: every slice in `cohort.md` is settled or cut; integration head equals the last
   settled slice or descends from it only by
   recorded land commits; `main` contains the base.
4. Cut: <none | revert commits for cut slices>; finished repairs of a cut repair slice stay, and its
   open findings go to step 7.
5. Verify local full-suite evidence for the landing tree after cuts and any subsequent repairs.
   Rerun after conflict resolution. Draft landing pull request `cohort/<slug>` -> `main`; its body lists tickets, slices and the
   release classification.
6. Full CI on the landing head, passing: rerun a failed job once, then test it at the base;
   repair a defect in the change on `cohort/<slug>` and re-run; a base failure is a stop.
7. Whole-change review through converge-review, from land's host (<host>). Not waivable. Before
   each disposition is published, undecided ticket candidates go to the owner as one batch.
8. Azure deploy review: <required — trigger | not required — why>. Not waivable when required.
9. Merge: only when `merge` is `true` in the verified launch file and the owner started land, and
   the live CAS Invocation Authority permits a cohort merge on that grant —
   <granted: merge procedure at ready_for_merge | not granted: halt>.
10. Release status of the merged `main`; tagging is a separate owner action, after the
   owner has read what the release command prints without `--push`.
11. Landing report: the decided ticket candidates, then the tickets awaiting a live smoke test.

## Owner actions after landing

Ticket closure, server restart, deployment, live smoke tests: <per ticket>.

## Unverified

<or none>
```

## ledger.md

```markdown
# Ledger for cohort <slug>

## Phase and review handoffs

<for each transition record candidate, host, phase, role, override sources and scopes,
requested and observed model and effort separately, control, selection evidence,
cycle and round, reviewed and resulting revisions, approvals, diagnosis evidence,
pending decision and affected dependencies, next step>

## Plan phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <what telemetry showed, or unknown>
Base: <commit> | Authority heads read: <document id and version per authority>
Check: <check.md outcome>
Verification: <full per slice | T-0904 trial, pair IDs and full checkpoints>
Decisions put: <date> | Answered: <date>
Launch file bound: <SHA-256 written to ledger.json>

## Run phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <...>
Owner command: `<cohort run ... as typed>`, <date>
Launch authority: <launch.json verified, SHA-256 | earlier launch recorded in this ledger, SHA-256
verified, relied on>
Resumes: <date — compaction in the same session, or new session with the command retyped; launch
check repeated, same digest; or none>

Main pinned: <commit> | Integration branch created at: <commit>
Worktree: <path> | Cache root: <path>

### Slice <id>

State: <in progress | settled | halted>
Start head: <commit> | Final head: <commit> | Reviewed head: <commit or n/a>
Tests red at start: <test — reason seen>
Gates: <checks, selection reason, tested tree, results including skips and elapsed time>
Trial only: <last full tree, next full checkpoint or none, fallback and reason>
Trial costs: <coding and non-overlapping waits by activity, tokens or unknown, retries,
delayed failures, slices and commits since introduction, repair time and owner help or none>
Mutations: <test — mutation — failure seen — restored>
Mismatches and in-fence fixes: <or none>
Carried to the repair slice: <finding, from the work or its review — evidence — introduced by the cohort or older; or none>
Review: <host, model, effort requested/observed; outcome; record path> 
Base defects: <or none>
Outcomes (repair slice only):

| Finding | From | Introduced or older | Outcome | Commit, or condition and reason |
|---|---|---|---|---|

## Land phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <...>
Owner command: `<cohort land ... as typed>`, <date>
Launch authority: <launch.json verified, same SHA-256 as the run | earlier launch recorded in this
ledger, SHA-256 verified, relied on>
Run stopped: <evidence> | Land worktree: <path>
Differences between landing.md and the launch authority: <or none>
Cut reverts: <commit per cut slice, or none> | Land commits: <commit — reason, or none>
Steps done: <step numbers>
Tickets opened: <candidate — ticket, as each is opened; or none>
Landing pull request: <url> | Head: <commit>
Local full suite: <tree, environment, result and evidence after final changes>
CI: <run ids and result> | Whole-change review: <passes, outcome>
Azure review: <result or not required> | Merge: <commit or halted at ready_for_merge>
```

## Halt report (appended to ledger.md)

```markdown
### Halt <n> — <slice id | land step n> — <date>

Condition: <unresolved required check | design mismatch | owner decision | outside authority | introduced defect | phase setting | diagnosis>
Evidence: <what was observed, with paths and commits>
Diagnosis: <cause, alternatives, affected dependencies and recommendation or none>
Question: <one sentence the owner can answer>
Settled so far: <slices>
Options: <cut scope | accept a documented residual | re-plan (default)>
```

## Dispatched-context return

A checker or reviewer the worker dispatches ends its reply with this block, after any record
its own procedure requires (a review in the review-records form, a check in `check.md`).

```text
STATUS: <complete | blocked | failed>
SLICE: <slice id | n/a for a pre-launch check>
HEAD: <the commit it read>
REVIEW: <record path or comment URL, and outcome>
NOTES: <limitations, what was not verified>
```

Only `complete` with a head that matches Git is success.

## check.md

```markdown
# Pre-launch check of cohort <slug>

Checked by: <fresh context, host, model and effort requested / observed, dispatch handle> at
base <commit>
Inputs given: <procedure, cohort.md with all raw inputs, decisions.md, briefs, base path>
Record the independent result before reading the author's assessment, including on re-checks.
Verification: <confirm affected tests, risk, full checkpoints and independent review for each trial pair, or full per slice>
Joint feasibility across slices: <independent execution, assumptions and evidence
or conflict, counterexample, affected dependencies and missing evidence>

| # | Brief | Finding | Blocking | Resolution (filled by the author) |
|---|---|---|---|---|

Result: <no blocking findings | blocking findings remain>

Author comparison (append only after the independent result): <author's execution
or conflict and evidence, differences and resolution>

## Re-check <n>

<repeat the check above on revised raw inputs, withholding prior comparisons>
```

## report.md

```markdown
# Completion report for cohort <slug>

| Slice | Final head | Tests added | Review | Notes |
|---|---|---|---|---|

Carried findings repaired: <finding — commit; or none>
Ticket candidates: <finding — D1, D2 or D3 — how ordinary use reaches it and what then happens; or
none>
Accepted without a ticket: <finding — reason; or none>
Mismatches recorded: <or none>
Base defects: <or none>
Not verified: <or none>
Trial: <cohort, checkpoints, observed costs and misses, comparable full runs, estimates,
unknowns, maintenance and recovery burden, or not selected>

# Landing report

Landing pull request: <url> | Merge commit: <commit or not merged>
Reviews: <whole-change, Azure, release>
Release status: <status at the merged commit>
Ticket candidates decided: <finding, from run or land — ticket opened, or accepted by the owner; or none>
Trial outcome: <add landing waits, failures and recovery, then recommend keeping, adjusting or
dropping the trial for owner assessment, or not selected>
Tickets landed and awaiting a live smoke test: <ids>
```
