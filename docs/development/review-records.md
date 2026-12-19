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
**Origin:** <introduced | pre-existing | unknown>
Category: <category>
```

Origin is judged against the merge base of the reviewed candidate. A finding is
`introduced` when its defect is absent at the merge base, including a pre-existing
defect the branch newly exposes or copies to a new site; it is `pre-existing` when the
same defect reproduces unchanged at the merge base. Cite the evidence either way. Use
`unknown` only when neither could be established, and say what is missing.

Follow with concrete file:line evidence. CONFIRMED means exercised or verified;
PLAUSIBLE names an unexercised mechanism. Close with deliberately excluded work.
Nominate failure records only for branch regressions or confirmed pre-existing
defects that escaped a gate live and in scope at the time; prose/style/convention
findings do not qualify. Include proposed failure_class, severity and caught_by_gate.
The author writes any authorized record and may contest its classification.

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

### Stopping rule

This rule is CAS owner policy. It replaces the stopping decisions and continuation
signals of the shared `project-policy/policies/review-cycle.md`; that contract still
governs authorization, counting, required evidence, the round-4 ask, self-introduced-defect
disclosure and the separate recording of reviewed and resulting revisions.

After every round's disposition, round 1 included, another full independent review
round runs only when the review just completed:

- made a blocking recommendation, or
- reported a finding of `medium` or `high` severity whose origin is `introduced`.

Nothing else continues the cycle. Low-severity findings, and findings of any severity
that are `pre-existing`, are settled at disposition: repaired, or ticketed under the
deferral conditions above. A failure-record nomination is still made and recorded, and
does not by itself continue the cycle. A finding's surface (production code, tests,
gates, CI or prose) does not affect the decision. The rule reads what the review
reported, not whether the disposition repaired it.

A missing severity or origin is unknown, never `low` or `pre-existing`. Resolve it
before applying the rule: the reviewer supplies it, or the author establishes it from
the merge base with cited evidence that the reviewer may contest. Until then the round
is undecided and the cycle is not ready.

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
| 2 | One `medium` finding, `pre-existing` | Converged; the finding is repaired or ticketed |
| 2 | One `medium` finding, `introduced` | Another round |
| Any | A blocking recommendation and no `medium`/`high` `introduced` finding | Another round |
| 2 | A finding whose origin was not established | Undecided until the origin is established |
| 1 | Only `low` findings, all `introduced`, fixed at disposition | Converged |
| 2 | One `high` finding, `introduced`, in a test | Another round |

### Cycle state

Every disposition ends with one of:

- `**Cycle state:** converged — no signal.`
- `**Cycle state:** not settled — blocking recommendation.`
- `**Cycle state:** not settled — introduced <medium | high> finding (#<N>).`
- `**Cycle state:** undecided — <severity | origin> unknown (#<N>).`

When an earlier fix in the same cycle introduced a CONFIRMED defect and the round
converges, disclose it as `**Cycle state:** converged — no signal (self-introduced defect at pass <N>).`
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
