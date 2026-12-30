# CAS review records

Selected procedure.

## Evidence and roles

The shared bundle's `project-policy/references/review-evidence.md` is the single
portable evidence contract; activation requires that reference and its consumers
to be present in the verified bundle. CAS supplies the publication forms below.
Evidence identifies repository, exact base/head or base/candidate tree, cycle and
pass, actual dispatch/completion, requested and observed settings separately,
findings/checks/limitations and disposition-to-result mapping. A copied token is
correlation only. A fresh same-model reviewer is independent when author history
is absent; a different model label alone proves nothing. Unknown runtime settings
stay unknown. Failed, missing, truncated or wrong-candidate records are unresolved.
Assess compatibility explicitly before consuming a legacy format.

The author makes canonical changes and dispositions; the reviewer reads and posts
one findings comment per pass, never repairs or writes tickets. A mechanical merge
consumer verifies evidence without adjudicating findings. Preserve private evidence
in an owner-accessible durable location outside disposable worktrees. Publication
requires the authorized destination and scope.

## Review form

First line: `## PR review — pass <N>`. Then give soundness and the reviewer's blocking
recommendation (the human owns the final blocking decision), review depth, exact
cumulative candidate and dispatch provenance. Each numbered finding uses:

```text
### <N>. <CONFIRMED | PLAUSIBLE | REFUTED | NO VERDICT> — <claim>

**Severity:** <low | medium | high>
**Origin:** <introduced | pre-existing | unknown | none>
Category: <category>
```

Origin is judged against the merge base of the reviewed candidate, never against an
earlier round. A finding is `pre-existing` when the same failure is reachable and
reproduces unchanged at the merge base; every other established case is `introduced`,
including a defect the branch adds, alters, worsens, newly exposes or copies to a new
site, a defect in the branch's own commits that an earlier round missed, and a failure the
branch set out to fix that still reproduces, since the branch's claim to fix it is new.
Cite the
evidence either way. Use `unknown` only when neither could be established, and say
what is missing. This field is separate from the shared evidence contract's attribution
of a later finding to an earlier round's fix: that attribution is still recorded, and
does not change `Origin`. A `REFUTED` or `NO VERDICT` entry asserts no defect and
carries `**Origin:** none`.

Follow with concrete file:line evidence. CONFIRMED means exercised or verified;
PLAUSIBLE names an unexercised mechanism. Close with deliberately excluded work.
Nominate failure records only for branch regressions or confirmed pre-existing
defects that escaped a gate live and in scope at the time; prose/style/convention
findings do not qualify. Include proposed failure_class, severity and caught_by_gate.
The author may contest the classification with reasons in the disposition.
The coding session checks for an existing record first. During disposition it
announces and creates each qualifying record once under the current CAS Failure
Record Conventions and [standing SAGE access](project-policy.md#work-and-authorization).
If writes are restricted, report the outstanding record instead of writing it.

## Disposition form and complete repairs

First line: `## Review disposition — pass <N>`. The first body item is:

```text
| # | Verdict | Outcome | Note |
|---|---|---|---|
| <N> | <original verdict token> | <outcome> | <evidence or rationale> |
```

Outcomes are exactly `resolved as recommended`, `resolved differently`, `declined`,
or `ticketed as T-NNNN`. Record every finding, additional fix-pass findings, corrected
claims, authorized record/ticket identities, reviewed revision, resulting revision,
fix commit and post-fix checks. A ticketed CONFIRMED row's Note starts with D1–D4.
An unadjudicated PLAUSIBLE finding may be ticketed without a condition. Default to
repair; D1–D3 and their implementation form belong to [ticket procedures](ticket-procedures.md).

**D4 — Review surface expansion.** At disposition only, a confirmed repair introduces
a new contract/edit surface whose required renewed review cannot finish within the
remaining authorized cycle. Name the new surface and unmet review requirement.
Effort, size or a generic work budget is not D4, and D4 never applies at implementation.

Sweep all analogous consumer sites before calling a repair complete. Search existing
helpers and reuse an equivalent one; document a substantive behavior difference when
a new helper is justified. Keep unrelated edits out of staging. Reassess hook changes
and rerun affected checks after hook modifications.

Batch surviving nonblocking owner decisions once after deduplication against existing
tickets and shipped repairs; raise a blocking design choice promptly. A genuinely new
outcome needs authorization. Refresh the PR body if any claim changes and refresh
release classification after remediation. Revise a ticket whose intended end state
changes before close, preferably before merge. Have the reviewer assess a contested
decline; a contest of the stated ground goes to the owner.

## Coverage and stopping

Substantive workflow, policy, tooling, tests and code require independent cumulative
review. Existing contract/longstanding-defect/struggle triggers remain risk cues.
An editorial exception or exact-scope owner waiver is recorded explicitly.

### Diagnosis before repair

During implementation, at disposition and on resume apply the verified bundle's
`project-policy/policies/review-cycle.md#diagnosis-before-another-repair`.
In addition to the shared triggers, diagnose before repair when any of these holds.

- round two reports additional consequential introduced findings (medium or
  high `CONFIRMED` or `PLAUSIBLE`, or an introduced finding driving a block)
- a repair recreates a defect
- fixes oscillate between incompatible requirements
- evidence challenges the design
- a material departure from the approved plan is necessary

Act on evidence outside review as well. Preserve existing stops, including
design mismatches, and record any diagnosis made before a first review without
inventing a pass. Pause speculative fixes and dependent work. Use
[High diagnosis effort](project-policy.md#phase-selection), reconstruct the
passes and fixes, and compare all six shared diagnoses against the same revision
and joint feasibility evidence. Record the trigger, competing explanations,
counterexamples, uncertainty, affected files, consumers and dependent slices,
and checks for both original and reversing cases. Carry this record and any
pending decision through handoff.

The owner decides contradictory requirements and material redesign. Present the
evidence, affected dependencies, alternatives, tradeoffs and recommendation
before changing the contract or design. Continue independent work. Once the
cause is supported, resume ordinary authorized disposition and repair without
another approval. Diagnosis neither adds a round nor resets the count. It
cannot authorize another review or resolve a contest. Apply the stopping rule
below after disposition, preserving any pending decision as a prerequisite.

### Stopping rule

This rule is CAS owner policy. It replaces the stopping decisions and continuation
signals of the shared `project-policy/policies/review-cycle.md`; that contract still
governs authorization, counting, required evidence, the round-4 ask, self-introduced-defect
disclosure and the separate recording of reviewed and resulting revisions.

After every round's disposition, round 1 included, another full independent review
round runs only when the review just completed:

- made a blocking recommendation, or
- reported a `CONFIRMED` or `PLAUSIBLE` finding of `medium` or `high` severity whose
  origin is `introduced`.

Nothing else continues the cycle. `REFUTED` and `NO VERDICT` entries, low-severity
findings, and findings of any severity that are `pre-existing` are settled at
disposition: repaired, declined, or ticketed under the deferral conditions above. A
failure-record nomination is still made and recorded, and does not by itself continue
the cycle. A finding's surface (production code, tests, gates, CI or prose) does not
affect the decision. The rule reads what the review reported, not whether the
disposition repaired it. A finding the reviewer withdraws when assessing a decline is
read as `REFUTED`; a decline the reviewer does not accept leaves the finding as reported.

A missing severity, origin or blocking recommendation is unknown, never `low`,
`pre-existing` or "no". Resolve it before applying the rule. Severity and the blocking
recommendation come from the reviewer only. Origin comes from the reviewer, or the
author establishes it from the merge base with cited evidence; when the author
establishes `pre-existing` for a `medium` or `high` finding, the reviewer assesses it as
for a decline. Until then the round is undecided and the cycle is not ready.

This rule takes effect when it reaches the default branch. A cycle already in progress
then finishes under the rule it started under unless the owner elects this rule for
that cycle. If the owner does, the origin of each finding from earlier reviews is
established as described above before the rule is applied.

Every finding is still reported with its severity and origin, and dispositioned.
Account for and test every disposition fix, including fixes that no further round
reviews, and record the reviewed and resulting revisions separately. Continue
automatically through round 3; ask the owner before round 4 and each later round, one
round per approval. Resumes, handoffs and fixes do not reset the count. Convergence is
neither zero findings nor permission to merge.

Worked cases:

| Round | What the review reported | Decision |
|---|---|---|
| 2 | One `low` finding, `introduced`, on production code | Converged |
| 2 | One `medium` finding, `pre-existing` | Converged; the finding is repaired, declined or ticketed |
| 2 | One `medium` finding, `introduced` | Another round |
| Any | A blocking recommendation and no `medium`/`high` `introduced` finding | Another round |
| 2 | A finding whose origin was not established | Undecided until the origin is established |
| 1 | Only `low` findings, all `introduced`, fixed at disposition | Converged |
| 2 | One `high` finding, `introduced`, in a test | Another round |
| 2 | One `medium` finding in the branch's first commit that round 1 missed | `introduced`; another round |
| 2 | One `high` finding: the failure the branch set out to fix still reproduces | `introduced`; another round |
| 2 | One `medium` `REFUTED` entry | Converged; the entry is declined |

### Cycle state

Every disposition ends with one of these lines. Where more than one signal or unknown
applies, name each, separated by `; `, and list every finding number it covers.

- `**Cycle state:** converged — no signal.`
- `**Cycle state:** not settled — blocking recommendation.`
- `**Cycle state:** not settled — introduced <medium | high> finding (#<N>[, #<N>…]).`
- `**Cycle state:** undecided — <severity | origin> unknown (#<N>[, #<N>…]).`
- `**Cycle state:** undecided — blocking recommendation unknown.`
- `**Cycle state:** blocked — <prerequisite> pending.`

`not settled` is the only state that runs another round. `blocked` means no signal is
present but a convergence prerequisite of the shared contract is unmet, such as a
pending reviewer assessment, owner decision or failing check; no round runs, and the
line is rewritten once the prerequisite is met. When an earlier fix in the same cycle
introduced a CONFIRMED defect and the round converges, append
` (self-introduced defect at pass <N>)` before the final period, as in
`**Cycle state:** converged — no signal (self-introduced defect at pass <N>).`
On a not-settled round, CONFIRMED findings that repeat a class from the previous round at
a different site also carry
`**Class:** <class> — the fix addressed <the instance | the class>.`
These rules govern all CAS work under this profile.

## Merge consumer and retirement

On separately authorized merge, refuse stale PR bodies (multiple commits with body
still equal to the first commit message), unanswered later review comments, incomplete
evidence or checks not bound to the resulting candidate. Historical review-shaped
comments without the exact heading require owner interpretation; do not guess.
Failed forge reads mean unknown, never absence. Convergence does not authorize merge.

Review measurement ended September 15, 2026. No split/precision measurement line,
exposure count, threshold, tooling-entry write or scheduled evaluation is required.
Preserve historical records and the standing failure log.
