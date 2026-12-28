# CAS workflow distribution

Build with shared workflow release `workflows-2026-12-28-6054976`
(`6054976674e1bfab099a462f0d86d32f6b96315e`), which supplies the v3 phase selector,
joint feasibility and diagnosis while retaining cohort launch verification. Use the shared packager with
`--declaration docs/development/distribution/composition.json --source cas=<candidate-root>`. The shared root is the packager checkout. This adds next and one shared smoke-test router plus complete project-owned deploy, Azure-review and cohort entry-point components. Canonical procedures and references remain in this CAS repository and must be delivered at the same reviewed revision; the skill installer does not install repository documents. Their required bindings fail closed when missing. The historical repository-overlay declaration under proposed is not the skill-folder installer input.

The complete bundle retains the eleven shared core skills and the independently managed personal SAGE dependency selected below. No generated installed bundle is tracked. Build/verify and a disposable install/rollback establish packaging, not authority activation.

## Phase selection and diagnosis rollback

Return to `workflows-2026-12-21-e56a3ce` (`e56a3ced84b4d47a735531816c34257260600f48`)
only with owner authorization. That release supports cohort launch but lacks the
[phase dependencies](../operations/references/dependencies.md). Finish affected
work or agree a stopping point with the owner. Preserve grants, cycle counts,
diagnoses and handoffs. Restore the matching prior CAS instructions and tests
together with the prior pin. For each changed installation verify destination
drift and the exact preceding package before using the logged transaction's
`rollback`. Stop on divergence. Run `verify`, repeat personal SAGE preflight
and fresh operation resolution on each restored layout, and record the result.
A source-only change leaves installations untouched.

## Cohort launch pin and rollback

The following earlier transition concerns adopting the launch check at
`workflows-2026-12-21-e56a3ce`. Its rollback removes that check.

The [cohort procedure](../operations/cohort.md) depends on two files the pinned release carries in
`project-policy`: `references/cohort-launch.md` and `scripts/cohort_launch.py`. The previous pin,
`workflows-2026-12-20-132b13f` (`132b13f895c15aa767114a4332373d9c0a389c1a`), has neither, so the
procedure and the bundle move together in both directions.

To roll back, with the owner's authorization:

1. Finish any cohort whose directory holds `launch.json`, or have the owner end it. The earlier
   procedure cannot read that file, and nothing converts it.
2. Revert the repository change that adopted the commands: the pin, the procedure, its templates
   and references, both entry points and the coverage maps.
3. For each installation, run the installer's `rollback` with that destination's exact current
   transaction, from the installation log, and then `verify`. It refuses a destination that has
   drifted; keep later edits and reconcile them first.
4. Repeat the personal SAGE preflight, resolve `cohort` in a fresh session, and record the
   rollback in the installation log.

Keep the files of launched cohorts in either direction. They are evidence, and a later phase may
still need them.

## Portable specialized runtime closure

The actual-host selector is `operations/references/runtime.md` (under
`docs/development/`), with canonical `codex-runtime.md` and `claude-runtime.md`
adapters beside it. All four procedures and the three distribution entry points
enter that selector. Use a compatible complete shared bundle containing
`project-policy/references/runtime.md`, both shared adapters and its reviewer asset.
Both Codex and Claude distribution layouts support guide-directed selection; layout
is not host identity. Missing repository documents block the dependent operation.

The primary repository already has an active installation. Each installation,
upgrade and rollback is recorded, with its transaction identifiers and rollback
steps, as a new entry in the checkout's installation log,
`.development-skills/installation-log.md`. Git ignores it and no workflow operation
reads it; it is history for recovery, not a gate. Historical cutover text describes that original transition; a new candidate
does not repeat activation or replace the active bundle. Stage and verify both layouts,
rehearse replacement/rollback on disposable copies, and record exact source revisions,
manifests, runtime hashes, host evidence and remaining live gates. A later replacement
requires fresh destination inventories, a complete plan and named owner authorization.
Preserve unrelated skills, CPML-finalize, reviewer assets and canonical code review;
verify restored bytes/modes/inventory and never overwrite later edits to force rollback.
Actual host trials are distinct from static checks, synthetic provider results and
live deployment/cohort/service acceptance. Packaging alone proves none of those.

## Personal SAGE dependency

New CAS consumer packages select the shared personal dependency contract. Use the
shared release pinned above and the CAS package from `005f201397e35cfc13022e3c8448dd1c5b8696fd`, whose manifest
SHA-256 is `3e3d23b009d1aa4644b810c5488cd27c747936e353fa81bce863b3ac4ce4a2fa`
and whose recorded `cas_release` is `v3.12.0-6-g005f2013`.
Rebuild it from a clone that carries the release tags: the manifest records
`git describe --tags`, so a tagless clone of the same commit, or a git configured
for a different commit-abbreviation length (`core.abbrev`), yields a different
`cas_release` and digest. Compare that string first when a rebuilt digest differs. The build also stamps that release and the source commit into the packaged
`SKILL.md` frontmatter as `metadata.version` and `metadata.source_commit`, so an installed
copy names what it was sealed from. The repository source frontmatter carries only
`name` and `description`; any other key, a hand-written version included, is refused. Verify the complete package before building. The trusted digest comes from this
reviewed declaration, never from an untrusted destination manifest.

From the compatible shared source, with absolute paths supplied explicitly:

```sh
python scripts/package_workflow_bundle.py "$OUTPUT" --platform codex \
  --declaration "$CAS/docs/development/distribution/composition.json" \
  --source "cas=$CAS" --sage-personal-manifest "$SAGE_PACKAGE/manifest.json" \
  --sage-manifest-sha256 3e3d23b009d1aa4644b810c5488cd27c747936e353fa81bce863b3ac4ce4a2fa
python scripts/package_workflow_bundle.py "$OUTPUT" --verify
```

Build a separate output with `--platform claude`. These two personal-dependency
arguments are required for this adoption: omitting them selects the shared
builder's compatibility default, which is not the new CAS candidate. Confirm
`sage_capability.mode` is `personal`, its source commit and trusted digest match,
the complete CAS roster is present, and no `sage` component is owned by the
workflow package. Composition's host prerequisites describe authenticated access
and review capability; the package arguments express the personal dependency.
Do not hand-edit a generated manifest to select it.

The standalone CAS installer owns `skills/sage` and `.skill-install`; the shared
workflow installer owns its separate consumer transaction and reviewer asset.
The bundled transfer entry point delegates to the selected personal skill's
transfer reference. It remains present for complete dependency closure.

For each actual runtime, run the installed bundle's
`project-policy/scripts/sage_capability.py --bundle /absolute/installed/skills
--runtime codex --personal-root /absolute/verified/personal-root`, substituting
`claude` for that runtime and an explicit supported `--target-kind` when required
by its installation layout. The preflight must return
`personal_verified_live_preflight_required` and all seven verified instruction
paths. Then perform the selected skill's live preflight. A missing installation,
untrusted identity, pending transaction or competing project copy blocks use;
there is no fallback to compatibility.

This is source adoption and package preparation. Existing installations and
untransitioned worktrees continue using their installed compatibility
bundle and exact installed `sage-operations` plus bundled transfer. Upgrade only
named consumers under separate cutover authorization, record each upgrade with the
exact installed identities in the installation log, and retain compatibility while
any consumer needs it. Canonical review and repository/vault policy remain required.
See [migration and acceptance](../../sage-skill/migration.md).
