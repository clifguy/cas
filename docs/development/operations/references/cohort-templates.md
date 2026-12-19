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

## Slices

| Order | Slice | Tickets | Depends on | Brief | Promise (one line) |
|---|---|---|---|---|---|

## File fences

| Slice | Non-test files it may change | Shared with |
|---|---|---|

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

<the checks this slice's paths select, beyond the full suite>

## Acceptance

<the ticket criteria this slice satisfies, quoted or cited>

## Unverified

<what the plan could not confirm at the base, or none>
```

## worker.md

```markdown
# Worker rules for cohort <slug>

These rules and the launch message are the worker's whole instruction. The briefs are the
approved plan; the worker does not present a plan or wait for approval.

1. Base. Each slice starts at the previous slice's recorded head on `cohort/<slug>`.
2. Tests first. Commit the brief's tests, then show each red test fails at that head for the
   brief's stated reason and each control passes. An import or collection error does not count.
3. Fence. Non-test source changes stay inside the slice's fence.
4. Add nothing the brief or a decision does not name: a new lock, flag, retry, error code,
   table or column is a design mismatch (rule 6).
5. Allowed without asking: modify an existing test (keep what it asserts; declare a removal);
   proceed past a minor brief-to-code mismatch and record it; fix a defect inside the fence and
   record it.
6. Stop only for: a design mismatch with the plan; a decision reserved to the owner that
   decisions.md does not answer; an action outside the launch message's grants.
7. Not stops: cache or temp-file denial (use the cache root); a stale local tracking ref (fetch);
   a review that cannot be dispatched with the requested settings when the launch message names
   a fallback (use it and record it). CI does not run on `cohort/<slug>`; the gates below are
   the run's checks.
8. Gates: <full suite against a throwaway database, ruff, pre-commit, lint-imports,
   `uv lock --check`, the release classifier against the slice base, app lint/build/test when
   `app/` is touched, the Azure deploy review when selected, one mutation per new test>.
9. Commit subjects carry the slice id. Never rebase, squash, amend or force-push the
   integration branch.
10. Per-slice review: <on, with fresh reviewer on <host> | off>.
11. Never: write to vault storage, start or stop the SAGE server, edit permission settings,
    run deployment workflows, merge, or answer for the owner.
```

## launch.md

```markdown
# Launch message for cohort <slug>

Status: <not ready to send — open owner choices: ... | ready to send>

The owner sends everything below the line into one new session on <host>, opened on
<absolute repository path>. No agent sends it on the owner's behalf. Before the owner decides,
each owner-only value below reads `OWNER CHOICE — recommended: <value>`.

---

Run and land cohort <slug>. The procedure is `docs/development/operations/cohort.md`; this
session runs the run phase, and the land phase runs in a fresh session I open later with
`cohort land <cohort directory>`. The cohort directory is <absolute path>. Everything below is
my explicit statement as the repository owner. It governs the run and the land phase of this
cohort only, through any halt and resume, and ends when the landing report is written or when I
say the cohort is over.

1. Approved plan. The briefs in `briefs/`, read with `worker.md` and `decisions.md`, are the
   approved plan. Decisions: <ids answered, and any answer that differs from the
   recommendation>.
2. Setup. The run worktree <host's worktree location>/cohort-<slug> and the land worktree
   <host's worktree location>/cohort-<slug>-land on `cohort/<slug>`, created after the land
   session detaches the run worktree from that branch, each provisioned with the installed
   workflow bundle; the locked environment; the cache root at <a path inside the
   host's writable roots, outside the repository>.
3. Publication. One push creating `cohort/<slug>` at `main` <commit>; pushes of
   `cohort/<slug>` by the run and, after the run has ended, by the land session; <per-slice
   review records: local only | posted where>; the draft landing pull request from
   `cohort/<slug>` to `main`, and its review and disposition comments. Nothing else is
   published.
4. Merge. <Merge is granted for the landing pull request once it is ready_for_merge. |
   Merge is not granted; landing halts at ready_for_merge.>
5. Review. Per-slice review <on | off>, dispatched on the run's host. Whole-change review:
   land launched on <other host | same host, and why>. Settings: <model and effort requested>.
   Fallback when those settings are unavailable: <settings>.
6. Findings. Base defects are recorded in the ledger, not ticketed during the run.
   <residuals accepted in advance, or none>.
7. Release classification expected: <patch | minor> — <category>.
8. Halts. A question this message and decisions.md do not answer is a halt: you never answer it
   for me. Never start the SAGE server or touch vault storage.
```

## landing.md

```markdown
# Landing plan for cohort <slug>

Status: draft until the run completes
Stop point: <merged | ready_for_merge>, as launch message item 4 states. The ledger's verbatim
copy of the launch message governs where this plan differs from it.

## Facts to re-read before use

| Fact | Value at planning | Re-read from |
|---|---|---|
| Merge grant | <recommended> | launch message item 4, ledger copy |

## Phases

1. Setup: run worker stopped (evidence); run worktree detached; land worktree on
   `cohort/<slug>`, bundle provisioned, policy resolved.
2. Preflight: the ledger's launch message matches its SHA-256; every slice in `cohort.md` is
   settled or cut; integration head equals the last settled slice or descends from it only by
   recorded land commits; `main` contains the base.
3. Cut: <none | revert commits for cut slices>.
4. Draft landing pull request `cohort/<slug>` -> `main`; its body lists tickets, slices and the
   release classification.
5. Full CI on the landing head, passing: rerun a failed job once, then test it at the base;
   repair a defect in the change on `cohort/<slug>` and re-run; a base failure is a stop.
6. Whole-change review through converge-review, from land's host (<host>). Not waivable.
7. Azure deploy review: <required — trigger | not required — why>. Not waivable when required.
8. Merge: as launch message item 4 states — <granted: merge procedure at ready_for_merge |
   not granted: halt>.
9. Release status of the merged `main`; tagging is a separate owner action after a release
   review.
10. Landing report, ending with the tickets awaiting a live smoke test.

## Owner actions after landing

Ticket closure, server restart, deployment, live smoke tests: <per ticket>.

## Unverified

<or none>
```

## ledger.md

```markdown
# Ledger for cohort <slug>

## Plan phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <what telemetry showed, or unknown>
Base: <commit> | Authority heads read: <document id and version per authority>
Check: <check.md outcome>
Decisions put: <date> | Answered: <date>

## Run phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <...>
Launch message SHA-256: <hash of the bytes between the fence lines below, as the owner sent
them, with no trailing newline added>

~~~~text
<the launch message, exactly as sent>
~~~~

Main pinned: <commit> | Integration branch created at: <commit>
Worktree: <path> | Cache root: <path>

### Slice <id>

State: <in progress | settled | halted>
Start head: <commit> | Final head: <commit> | Reviewed head: <commit or n/a>
Tests red at start: <test — reason seen>
Gates: <each gate — result>
Mutations: <test — mutation — failure seen — restored>
Mismatches and in-fence fixes: <or none>
Review: <host, model, effort requested/observed; outcome; record path> 
Base defects: <or none>

## Land phase

Host: <host> | Model: <model> | Effort: <effort> | Observed: <...>
Run stopped: <evidence> | Land worktree: <path>
Launch message hash verified: <yes> | Differences from landing.md or launch.md: <or none>
Cut reverts: <commit per cut slice, or none> | Land commits: <commit — reason, or none>
Steps done: <step numbers>
Landing pull request: <url> | Head: <commit>
CI: <run ids and result> | Whole-change review: <passes, outcome>
Azure review: <result or not required> | Merge: <commit or halted at ready_for_merge>
```

## Halt report (appended to ledger.md)

```markdown
### Halt <n> — <slice id | land step n> — <date>

Condition: <design mismatch | owner decision | outside authority>
Evidence: <what was observed, with paths and commits>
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
Inputs given: <procedure, cohort.md, decisions.md, briefs, base path>

| # | Brief | Finding | Blocking | Resolution (filled by the author) |
|---|---|---|---|---|

Result: <no blocking findings | blocking findings remain>

## Re-check <n>

Checked by: <...> | Findings: <table as above, or none> | Result: <...>
```

## report.md

```markdown
# Completion report for cohort <slug>

| Slice | Final head | Tests added | Review | Notes |
|---|---|---|---|---|

Findings carried: <or none>
Mismatches recorded: <or none>
Base defects: <or none>
Not verified: <or none>

# Landing report

Landing pull request: <url> | Merge commit: <commit or not merged>
Reviews: <whole-change, Azure, release>
Release status: <status at the merged commit>
Tickets landed and awaiting a live smoke test: <ids>
```
