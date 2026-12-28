# Specialized procedure dependency contract

Selected dependency contract. Distribution alone does not change policy: the
profile and the procedures it binds do.

Local procedure files and runtime references are retained at canonical repository paths. The skill-folder composition is
`docs/development/distribution/composition.json`. Resolve all repository paths from the intended project root.
The separately verified eleven-skill shared core supplies project-policy, kickoff,
commit, converge-review, review-pr, disposition, merge, ticket-management,
open-ticket, close-ticket and transfer. Read each selected skill's runtime resources;
a name alone does not satisfy the dependency. A cohort phase also needs project-policy's
`references/cohort-launch.md` and `scripts/cohort_launch.py`; a bundle without them blocks the
phase. The selected SAGE capability is an
explicit external dependency and must be resolved through shared project-policy.

Resolve only authorities applicable to the selected operation and effects. Read
CAS Invocation Authority when establishing an action grant; PR Review Conventions
for independent review/disposition; Release Classification for release-impact
judgment; Ticket Conventions and the named methodology for cohort/ticket work;
Cloud Deployment Discipline for deploy or deployment-surface review. Retrieve a
needed live authority from the correct SAGE deployment and follow supersession
lineage and the target vault configuration. Unavailable or conflicting required
authority blocks that operation. Documentation-only smoke selects the intended
diff and validates documents without unrelated cloud, cohort, ticket or service
reads. Unactivated candidate source is never an authority fallback.

Resolve Git, authenticated GitHub access, Azure CLI identity/scopes when relevant,
current tenant/environment mapping, served endpoints/contracts, and actual runtime
execution/browser/collaboration tools from the intended environment. Capability
absence is a blocked prerequisite, not a successful no-op. A direct Azure review
resolves the existing commit operation and explicitly requires cas-azure-review;
there is no new azure-review resolver operation. Apply structural triggers to both
rename paths and inspect runtime dependency additions in ordinary source semantically.

Gate-status measurement is retired; no exposure counter, threshold, per-pass
observation or scheduled retrospective is restored. The standing review gate and
failure-record discipline remain. CPML-finalize is preserved outside this package.
The cohort entry point is versioned like the other project skills. Installation, rollback and fresh installed discovery
require a separately authorized coordinated authority cutover.

Require [CAS phase selection](../../project-policy.md#phase-selection) and
the [pinned bundle](../../distribution/README.md) with selector input v3,
`project-policy/references/model-defaults.md`, `project-policy/scripts/select_reviewer.py`,
and joint feasibility and diagnosis in `project-policy/policies/review.md` and
`project-policy/policies/review-cycle.md`. Missing support blocks dependent work.

## Runtime closure

All specialized consumers enter [runtime selection](runtime.md). Deliver that file,
[Codex mechanics](codex-runtime.md) and [Claude mechanics](claude-runtime.md) with
the canonical repository revision. The selected compatible shared bundle must include
its actual-host selector, both workflow adapters and reviewer asset. Read only the
actual host adapter; missing closure blocks the affected operation. An existing
installation is not permission to replace the active package. Replacement and
rollback require their named authorization and fresh destination drift verification.
