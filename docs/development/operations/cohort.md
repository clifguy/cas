# Cohort

Selected procedure.
Read [Runtime selection](references/runtime.md) and [dependencies](references/dependencies.md).
Every artifact this procedure names is instantiated from
[the cohort templates](references/cohort-templates.md).

A cohort is two or more related tickets delivered as one change. They are planned once as an
ordered series of slices. One long-running worker builds the slices in order on an integration
branch, and a fresh session lands the result. Each phase leaves files, and the next phase
starts from those files alone.

## Purpose and fit

Use a cohort when tickets depend on one another, share files, or share a design that ought to
be decided once. Independent tickets of the same shape also fit: they become slices with no
dependency between them. For a single ticket, use kickoff.

The procedure exists so that the expensive judgment is spent once, in planning, and so that
the run stops only for judgment, not for friction. A stop costs an owner interaction, so the
plan answers everything it can before launch, and the run treats environmental trouble as
something to repair, not to report.

## Invocation

One entry point, three phases: `cohort plan <cohort-dir>`, `cohort run <cohort-dir>` and
`cohort land <cohort-dir>`. The project profile selects this procedure through the shared
resolver's `batch` operation slot, with binding `cas-cohort` and responsibility
`cohort-procedure`. Resolve that operation before each phase, in a checkout whose workflow
bundle is installed. The plan phase writes no repository file and may resolve in the primary
checkout; the run and land phases resolve in their own worktrees once setup has provisioned the
bundle there.

Initiation follows the live *CAS Invocation Authority*. Plan and run are local and reversible,
so they run under the plan approval and the launch message. Land runs to `ready_for_merge` on
the same footing: the one launch message governs both the run and the land phase. It merges
only when that cohort's launch message explicitly grants merge; otherwise it halts at
`ready_for_merge` and the owner runs merge. Ticket closure, restarting
the local SAGE server, deployment and live smoke tests are never granted to a cohort.

## Cohort directory

The cohort directory is `work/cohort-<slug>/` in the primary checkout. The `work/` folder is
git-ignored, so the files survive worktree removal and are visible to every phase. It holds:

| File | Written by | Contents |
|---|---|---|
| `cohort.md` | plan | tickets with their current heads, base, integration branch, slice order, dependencies and file fences |
| `decisions.md` | plan | owner decisions with recommendations, and the owner's answers |
| `briefs/<slice>.md` | plan | one brief per slice: scope, files, tests, acceptance |
| `worker.md` | plan | the worker's standing rules for this cohort |
| `launch.md` | plan | the launch message enumerating the authority granted for the run and the land phase |
| `landing.md` | plan | the landing plan |
| `ledger.md` | plan, then run and land | progress, one section per phase and per slice |
| `check.md` | plan | the independent pre-launch check of the briefs |
| `reviews/` | run and land | review and disposition records not published to the forge |
| `report.md` | run, then land | completion report, then landing report |

Nothing else is needed to resume or land a cohort. A file the procedure names but the plan did
not produce is a planning defect: stop and repair the plan, not the run.

## Plan phase

The plan phase produces every file in the table above except the reports, and ends when the
owner has answered the decision sheet and sent the launch message. It writes nothing to the
repository and changes nothing in any vault.

1. **Resolve the tickets.** For each ticket read its current head through supersession
   lineage, its full body and acceptance, and its dependency and reference edges. Record each
   head's document id and version token in `cohort.md`. A ticket that cannot be resolved stops
   the plan. Line numbers in a ticket body are hints from when it was written: re-locate every
   cited defect at the base. An acceptance item already met at the base is recorded with its
   evidence, and its slice proves it (a test, or a mutation showing an existing test catches
   the old behavior) instead of rebuilding it.
2. **Read the code.** Trace every acceptance criterion to the files and tests it touches,
   including the CI jobs and scripts that exercise them, per the
   [checks procedure](../checks.md). Record which gates apply: the Azure deploy-review path and
   semantic triggers, the real-model gate, the release class. Where a gate or the release class
   turns on an unanswered decision, record it as conditional on that decision. List other
   in-flight work (open branches and pull requests) that touches a file in any fence, and
   record the expected conflict in the affected brief.
3. **Cut slices.** Order the work so each slice builds on the last and leaves the suite green.
   Give each slice a file fence (the non-test files it may change, narrowed to a region of a
   file where only that region may change), the tests it writes first and their controls,
   its promise (the behavior a reader can check afterwards), and its dependencies. A finding a
   ticket defers stays deferred. Two slices whose fences overlap must be ordered.
4. **Write the briefs** from the brief template, one per slice. A brief is the whole scope of
   its slice. Every path a brief cites must exist at the base or be created by an earlier slice.
5. **Collect owner decisions.** Every interface, convention or tradeoff a brief depends on that
   is reserved to the owner goes into `decisions.md`, with a recommendation and what the owner
   should know to decide. Briefs are written for the recommended answers. Put the sheet to the
   owner before launch, as one batch. No decision is deferred to the run.
6. **Check the plan independently.** A fresh context with no author history reads the briefs,
   `cohort.md`, `decisions.md` and the code at the base, and reports into `check.md`: fence
   gaps, missing or stale paths, ordering errors, tests that cannot fail at the base, decisions
   a brief takes without the sheet. The author repairs the plan and fills the Resolution
   column; the same checker, or another fresh context, re-checks the repaired plan, until the
   report has no blocking item. Repair against the recommended answers while the sheet is
   open; an answer that differs from a recommendation reopens the briefs it touches and their
   check.
7. **Write the worker rules, launch message and landing plan** from their templates. The launch
   message enumerates every grant for this cohort, for the run and the land phase alike: setup,
   publication (including the landing pull request and its review records), the review
   settings, the merge grant (granted or withheld, never implied), and the standing halts. It
   names the cohort directory, the run and land worktrees and the cache root by absolute path. Until the owner
   decides, each owner-only choice is marked `OWNER CHOICE` with its recommendation, and the
   launch message is marked not ready to send. An item still marked `OWNER CHOICE` grants
   nothing.
8. **Start the ledger** with the header for the plan phase: host, model, effort, base, and the
   heads of the governing authorities read.

The plan phase is complete when the owner's answers are recorded verbatim in `decisions.md`, the
briefs agree with them, and the owner has sent the launch message. The owner sends it: no agent
sends it on the owner's behalf.

## Run phase

One worker builds every slice, in the order `cohort.md` gives, on the integration branch. It is
the only writer for the whole run. It follows the cohort worker lifecycle in the
[runtime contract](references/runtime.md).

**Setup.** Save the launch message into the ledger's launch block exactly as the owner sent it,
with the SHA-256 of those bytes as the template defines them, and re-read it at every resume. A
message that still carries an `OWNER CHOICE` marker is not a launch: stop. Resolve policy for kickoff and commit in the run worktree. Pin `main`, create the
integration branch `cohort/<slug>` from it with one push, and record both commits. Prepare the
locked environment. Give the run a writable cache root under the run's scratch folder. Point a
tool cache at it (`XDG_CACHE_HOME`, `UV_CACHE_DIR`, `npm_config_cache`, `HF_HOME`) only when
its default location is not writable, so a cache denial never stops the run. A moved cache
starts empty: when the run has no network access, first copy the populated default into it,
since the gates read the embedding model and the package caches. Configuration directories,
such as the GitHub CLI's, are not caches and stay where they are.

**Per slice.**

1. Confirm the worktree is on the integration branch at the previous slice's recorded head.
   Open the slice's ledger section as in progress, with that start head.
2. Write the brief's tests first, commit them, and show each fails at that head for the
   brief's stated reason. An import or collection error is not that reason.
3. Implement inside the fence. Run the gates the brief lists and the [checks](../checks.md) the
   slice's paths select, with one discriminating mutation per new test, restored exactly.
4. Commit with the slice id in each subject line. Push the integration branch.
5. If the plan asks for per-slice review, dispatch a fresh reviewer on
   `<previous slice head>..<slice head>`; the author dispositions it. Records go in `reviews/`.
   The stopping rule is the one [review records](../review-records.md) state.
6. Record the slice in the ledger: heads, gates, mutations, mismatches, review outcome, and the
   reviewed head separately from the final head. Mark it settled.

**Allowed without asking.** These are the worker's defaults; the launch message may narrow
them.

- Modify an existing test. Setup may change; what the test asserts stays, and a test whose
  behavior is removed is replaced or declared in the test-surface allowlist with a reason.
- Proceed past a minor mismatch between a brief and the code, such as a moved line, a renamed
  helper or a consequential edit the brief did not foresee, and record it in the ledger.
- Fix a defect the slice uncovers when the fix stays inside that slice's fence. Record it.

**Stops.** The worker stops only for:

- a design mismatch with the plan: the brief or design cannot deliver its promise, or doing so
  needs a new mechanism the plan did not name;
- a decision reserved to the owner that `decisions.md` does not answer;
- an action outside the granted authority.

A stop writes the halt report from its template into the ledger and leaves the run resumable.
The worker never answers for the owner.

A change that needs a mechanism no brief or decision names, such as a new lock, flag, retry,
error code, table or column, is a design mismatch.

**Not stops.** Repair these and record them: a cache or temporary-file write denied by the
sandbox; a local tracking ref that failed to update after a successful push (fetch to repair);
a review that cannot be dispatched with the requested settings when the launch message names a
fallback. CI does not run on the integration branch; the run's gates are the local ones each
brief lists.

**Resume.** On compaction, restart or a new session, read the launch message and the ledger,
verify the integration branch head against the last settled slice, and continue with the next
unsettled slice. When a slice is in progress, the head may be ahead of its start head by that
slice's own commits, identified by the slice id in their subjects: verify that, then continue
the slice from its first step not yet evidenced in the ledger or the commits. Any other head is
a stop. Never rebuild a settled slice.

The run ends when every slice is settled, or at a stop. The worker writes the completion report
from its template: the stack, findings carried, mismatches recorded, base defects, and what was
not verified.

## Land phase

Land runs in a fresh session that has none of the run's conversation. The owner opens it with
`cohort land <cohort-dir>`; the launch message saved in the ledger is its authority. It reads
only the cohort directory, the repository and the forge. Once the run worker has stopped
writing, the land session is the only writer of the integration branch. Launching land on the
other host from the run is how the whole-change review becomes a cross-host review.

1. **Setup.** Verify the run worker and its execution sessions have stopped writing, as the
   [runtime contract](references/runtime.md) requires for a resume; unknown state is a stop.
   Detach the run worktree from the integration branch (`git -C <run worktree> switch
   --detach`), since Git checks a branch out in one worktree only, then create the land
   worktree on `cohort/<slug>`, provision the workflow bundle and resolve policy there.
2. **Preflight.** Read the launch message from the ledger's launch block and verify its SHA-256;
   a mismatch is a stop. Where `landing.md` or `launch.md` differs from it, the ledger copy
   governs; record the difference in the ledger's land section. Read `landing.md`, `report.md`
   and the ledger. Verify that every slice in `cohort.md` is settled, unless a cut is recorded
   as described below; that `main` contains the base; and that the integration branch head
   equals the last settled slice head, or descends from it only through commits the ledger's
   land section records. A run that ended at a stop without a recorded cut is not landed.
3. **Cut.** The owner may answer a halt by cutting the remaining slices. The land session copies
   that answer verbatim, with its date and the halt it answers, into the Cuts section of
   `decisions.md`. Commits of a cut slice already on the integration branch are reverted there
   with one revert commit per cut slice, recorded in the land section; the branch is never
   rewound.
4. **Open the landing pull request** from the integration branch to `main` as a draft, through
   the commit procedure. Its body lists the tickets, the slices and the release classification.
5. **Checks.** Wait for the full CI run on the landing head; it must pass. A failed job is
   rerun once; if it fails again, run the same check at the base. A defect in the change is
   repaired on the integration branch under the commit procedure, recorded in the land section,
   and the checks run again. A check that fails at the base too is a stop: record the base
   defect and write a halt report.
6. **Whole-change review.** Run converge-review on the landing pull request: a fresh reviewer
   over the entire change, in addition to any per-slice review. This review cannot be waived.
7. **Deployment review.** When the change touches deployment, infrastructure or a migration, by
   the path or semantic triggers of the [checks procedure](../checks.md), run the Azure deploy
   review on the landing head. It cannot be waived.
8. **Merge.** When the launch message grants merge, merge through the merge procedure once the
   pull request is `ready_for_merge`. Otherwise halt there and report.
9. **Release.** Record the release status of the merged `main`. A release is tagged only by a
   separately authorized owner action, and only after a review of the release change; that
   review cannot be waived.
10. **Report.** Append the landing report to `report.md` and end by listing the tickets that
    are landed and awaiting a live smoke test.

Land stops for the same three conditions as the run, and for the stops named in its steps. On
compaction, restart or a new session it re-reads the launch message and the ledger, and resumes
at the first step the land section does not record as done.

Ticket closure, restarting the local SAGE server, deployment and smoke tests stay with the
owner. Landing never closes a ticket.

## Hosts

Each phase can be launched on Claude Code or on Codex, chosen at launch. Nothing in this
procedure assigns a phase to a host. Host mechanics live in the per-host adapters that the
[runtime selection](references/runtime.md) names. No phase depends on a feature only one host
has; such a feature is an optional accelerator.

The ledger records which host, model and effort ran each phase, and which ran each review,
requested and observed separately. Reviewing on the other host from the one that wrote the code
is the recommended default for the whole-change review: the owner launches land on the other
host from the run, and land's reviewer is dispatched from there. The launch message may override
it. Neither host adapter names a way for one host to dispatch a reviewer on the other, so
per-slice review is dispatched on the run's host.

## Never

No phase writes to vault storage directly, starts or stops the SAGE server, edits permission
settings to get past a refusal, rebases or force-pushes the integration branch, answers a
decision for the owner, or closes a ticket. A grant not written in the launch message does not
exist.

## Provenance

This procedure replaced the batch procedure in December 2026. Batch ran independent tickets of
one shape in parallel and had not been used since May 2026. The cohort shape was proven twice
by hand in December 2026, on a dependent cohort, and its hand-built files are the models for the
templates.

The name was checked before it was fixed: neither Claude Code 2.1.300 nor the Codex CLI
0.179.0-alpha.5.1 has a built-in command or skill named `cohort`. Claude Code does have a
built-in `batch`, which takes precedence over a skill of that name. The shared resolver still
names the operation slot `batch`.
