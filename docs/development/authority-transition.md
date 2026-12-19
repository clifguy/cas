# Development authority transition

**Adopted.** The owner-authorized coordinated cutover is complete: guide and profile
selection are live. The local activation receipt that gated each operation during
the changeover was retired in December 2026; no operation reads it and a new
worktree needs nothing supplied before work starts. Its entries continue as the
checkout's git-ignored installation log, `.development-skills/installation-log.md`,
which records each installation, upgrade and rollback. The installer's
verification still refuses an installed bundle whose files differ from its package
manifest, and the build still refuses a personal SAGE dependency that does not match
the pinned digest in [workflow distribution](distribution/README.md). No installation or SAGE supersession is performed by repository edits.

## Selected candidate bindings

This table is human-readable, not resolver input. The selected v3
profile is `.development-skills/project.json`; its policy is
[project-policy.md](project-policy.md). Activation must verify actual selection
from a compatible complete bundle in a fresh context.
Do not invent a `next` resolver operation.

| Existing operation | Required supplementary CAS procedure |
|---|---|
| kickoff | checks.md; release.md; ticket-procedures.md |
| commit | checks.md; release.md; existing canonical cas-code-review |
| review-pr | checks.md; review-records.md; existing canonical cas-code-review |
| converge-review | checks.md; review-records.md |
| disposition | review-records.md; ticket-procedures.md; release.md; checks.md |
| merge | checks.md; review-records.md; release.md |
| push | publication.md; project-policy.md |
| pull-request | publication.md; release.md; review-records.md; project-policy.md |
| ticketing | ticket-procedures.md; operations/triage.md for the explicit read-only triage entry |
| smoke-test | operations/smoke-test.md |

Every core operation also receives project-policy.md. The canonical review is a
replacement only for commit/review-pr; other entries supplement shared duties.
Ticketing/smoke-test rows record sibling interfaces, not core delivery claims.
[The obligation map](proposed/obligations.json) and independent
[source roster](proposed/required-obligations.json) make source coverage auditable.

The triage entry point resolves `ticketing` and explicitly selects the required
`operations/triage.md` supplement for its read-only path. An unsupported route blocks that consumer until
an approved binding exists. It does not authorize a resolver schema extension.

## Authority receipt and bounded replacement

Refreshed September 15, 2026 through the local SAGE deployment serving build
`2.5.0+aba8bb7`. Its live inventory includes `cas`; live configuration declares
ticket audience/reach and `supersedes`. Current head candidates had no inbound
supersedes successors on refresh:

| Authority | Head identifier | Candidate treatment |
|---|---|---|
| PR Review Conventions v18 | `2fc3d182_cas_pr_review_conventions` | Preserve forms; approved candidate coverage and shared three-round rule |
| Ticket Conventions v29 | `fc229ba2_cas_ticket_conventions` | Preserve CAS schema, graph and deferral obligations |
| Release Classification v2 | `29251490_cas_release_classification` | Bind existing classifier and owner release boundary |
| Invocation Authority v1 | `a499338f_cas_invocation_authority` | Preserve named authorization boundaries |
| review-pr tooling v16 | `76020a58_review_pr_independent_pr_stage_review_gate` | Measurement retired; gate and failure log retained |

Read these through current live lineage before activation. Identifiers here are
receipts, not permanent head selectors. Complete source captures and execution
evidence remain outside this candidate; publication receipts identify their hashes.

The old gate-status measurement procedure is retired, not migrated: no exposure
counter, threshold, scheduled evaluation or retrospective is revived. Preserve
historical captures and existing installations. Standing failure records continue.

## Activation and rollback

Separate owner approval must name the coordinated CAS revision, compatible shared
bundle and manifest, live-authority transition, installation paths and rollback.
Pause affected operations, back up the complete installation, then change authority
pointers and any approved SAGE supersessions together. Verify one effective route
from a fresh context, complete dependency inventory and runtime behavior before
resuming. A source PR is not installed or activated acceptance.

Keep the working transfer dependency until external SAGE integration passes its
separate acceptance. CPML-finalize is excluded. Broader batch/deploy/code-review
relocations are excluded; canonical code review stays where it is. Rollback restores
the complete compatible consumer/policy set and explicitly reinstates authority;
never mix selected old and new files. No merge, deployment, release/tag, service
write, cleanup or ticket closure is authorized by these candidates.

## Publishing the transition source

Spent: the transition source has been published, and this record is kept for
history. The exact coordinated activation candidate was published and merged
through the retained pre-adoption workflow under separate owner authorization and
its exact-candidate review/check evidence, so that the source could land before
activation existed. The route never applied to ordinary work using the selected
workflow, never supplied a receipt, and never authorized installation or live
supersession. Source publication remained distinct from cutover.

The "Activation and rollback" section above remains in force for any later
re-activation or rollback of the coordinated transition. The cutover-receipt
section below is history only.

## Cutover receipt (history)

Retired with the receipt gate and kept as a record of the original cutover. No
current operation reads the receipt this section describes, and its rollback
paragraph is superseded by "Activation and rollback" above.

Before authorizing activation, review the coordinated repository/package bytes and
concrete live review and ticket-conventions successors, including the ticket D4
wording. Preserve full predecessor source bytes and metadata. Refresh lineage before
any authorized supersession, verify terminal state and read back each new head.
Only then supply `.development-skills/activation-receipt.md` with the owner's exact
decision, canonical CAS source identity, compatible installed manifest identity,
fresh current authority heads/readbacks and rollback locations. A placeholder is
not evidence. Recheck those facts when relying on the receipt. If they are missing,
changed or unverifiable, stop the affected operation. Disposable acceptance may use
a clearly synthetic receipt only inside its fixture, never as live evidence.

Rollback restores the prior complete installation transaction and repository
revision, and separately reinstates live authority under explicit authorization.
Do not assume file rollback reverses SAGE supersession. Reconcile partial cutovers
before resuming operations; preserve retained predecessor bytes and exact readbacks.
