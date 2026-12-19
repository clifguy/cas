# SAGE skill maintenance and package preparation

`skills/sage/` is the canonical operational skill, owned by CAS. It is independent
of the development-workflow distribution and named `sage` on every supported host:
Claude, Codex and Gemini. Claude and Codex are installed by the transactional
installer; Gemini, which keeps skills in a managed store with no path on disk, is
installed by uploading a zip.
The retained source provenance is in `source-provenance.json`; `coverage.md` maps
all gap and portability obligations. Hosted vault documents are historical inputs
only. No future vault storage or publication is selected. Distribution design is
an owner decision in a separate plan.

Edit this one operational core, retain progressive relative references and validate
against current served contracts, target-vault configuration and observed state.
Do not synchronize hand-maintained platform variants. Run the skill frontmatter
validator and `tests/skills/`; observable host decision trials are a separate gate
from static content and reference verification.

## Reproducible package

The supported build command requires a clean exact source revision. The build
stamps that revision's CAS release (`git describe --tags`) and commit into the
packaged `SKILL.md` frontmatter as `metadata.version` and `metadata.source_commit`;
the source frontmatter carries only `name` and `description`.

```sh
.venv/bin/python scripts/sage_package.py build --source "$PWD" --output /absolute/new-package
.venv/bin/python scripts/sage_package.py verify /absolute/new-package
```

The package manifest records canonical CAS commit, CAS Git release identity, every
file hash and mode. The manifest's SHA-256 is the package identity; retain it
outside the package as the trusted expected digest. `manifest.json` cannot hash
itself. Building twice from the same source produces identical bytes. This does
not create a new release/version stream or publish an artifact.

The package includes `sage/`, a small installer adapter and the exact pinned shared
transaction engine. The generated engine export in `scripts/sage_installer/` is
owned upstream by `resurrectionit/development-skills`; never hand-edit it. Update
it only from a reviewed exact export, record the upstream revision and hashes in
`scripts/sage_installer/runtime-manifest.json`, run upstream regression/fault tests and CAS integration tests.
No workflow roster, reviewer asset, source checkout, server package or third-party
Python module is needed at installation time. POSIX Python 3.10+ is required for
the shared transaction engine; other operating systems are unverified.

## Installer targets and transactions

Use an explicit existing personal configuration root. Codex's selected personal
root can be `$CODEX_HOME` (default `~/.codex`); Claude's can be
`$CLAUDE_CONFIG_DIR` (default `~/.claude`). Verify current native support and selected
path on the actual host before choosing a cutover target. Package labels do not
prove host discovery or precedence. These examples are for an authorized target:

```sh
python /absolute/package/installer.py plan --root /absolute/personal-root --target-kind codex-personal --bundle /absolute/package > /absolute/plan.json
python /absolute/package/installer.py apply --plan /absolute/plan.json
python /absolute/package/installer.py verify --root /absolute/personal-root --target-kind codex-personal
python /absolute/package/installer.py rollback --root /absolute/personal-root --target-kind codex-personal --transaction EXACT_TRANSACTION
```

Use `claude-personal` for Claude. Only `skills/sage` is installed. Manifest, lock,
receipts, transaction journal and exact before/after backups live under
`.skill-install`, never `skills/manifest.json` or another host-reserved location.
An existing unowned `skills/sage` requires explicit `--adopt skills/sage` on the
plan; the plan binds its observed bytes, not just its name. Read the plan before
apply. Drift, stale plans and concurrent locks refuse before mutation. An
interrupted installation blocks use until `recover` restores the recorded state.
Rollback requires the current exact transaction and refuses newer owned edits.
Retain package, trusted manifest digest, plan and transaction backup for recovery.

## Gemini: install by upload

The installer cannot reach Gemini's store, so its plan, transaction, receipt and
rollback do not apply there. Make the upload from a built package:

```sh
.venv/bin/python scripts/sage_package.py archive /absolute/package --output /absolute/sage.zip
```

`archive` verifies the package first and refuses one that fails, an output that
already exists and an output inside the package. The zip holds only the package's
`sage/` folder, byte for byte, with the stamped `SKILL.md`; archiving the same
package again gives an identical zip. It prints the zip's SHA-256. Keep the package
and the zip of every version you install: the previous zip is the only rollback.

These steps were observed in the Gemini macOS app on December 12, 2026. They are
the app's own controls and can change; confirm them on screen.

- **Install.** Customize > Skills > Create > Upload skill, then select the zip. An
  upload is refused while a skill named `sage` is installed.
- **Update.** Open the installed `sage` skill, then More options > Replace skill, and
  select the new zip. It replaces the skill in place and leaves one `sage` entry.
- **Roll back.** Replace the skill with the previous version's zip, then check it.
- **Remove.** More options > Uninstall or Delete. Neither has been exercised here.

**Check the installed version.** Gemini cannot hash its installed copy, and its own
statement that files match is a comparison of text, not a hash. Use More options >
Download to save the installed skill, then compare the SHA-256 of each file with the
package's `manifest.json`. The downloaded zip has no top-level `sage/` folder and its
own timestamps, so compare the files, never the two zips. Require exactly the files
the manifest lists under `sage/`, each with its manifest hash, and read
`metadata.version` and `metadata.source_commit` in the downloaded `SKILL.md`.

Download from the skill's own page, not from the Skills list. In one update, two
downloads from the list within a minute of Replace skill still returned the previous
`SKILL.md`; the download from the skill's page was current, and so was a later one from
the list. If a check fails right after an update, open the skill's page and download
again before replacing anything.

Where Download is unavailable, ask Gemini to list the skill's files and read each one
back as a skill resource, and read the stamp from `SKILL.md`. Read it as a resource:
the skill lookup rewrites the frontmatter. That fallback shows the version and file
list but does not prove the bytes.

**Automatic loading.** In a new Task conversation, a SAGE question that did not name the
skill loaded it, and the app showed the skill in use. In a new Chat conversation, Gemini
said it had loaded the skill only when asked afterwards, which does not prove it; that
conversation also had no SAGE tools. One observed load does not show that it always
happens. If it does not, name the skill in the request.

claude.ai also installs a skill from an uploaded zip of its folder, so the same zip is
the one to use there. Replacing an installed `sage` skill with this command's output was
observed on December 12, 2026. In the copy that the Claude desktop app synced, all seven
files were present and the stamp was correct. `SKILL.md` had lost one blank line from its
frontmatter, so its hash did not match the manifest; the other six files did. Check that
file by its stamp and a text comparison.

## Releasing an update to existing consumers

Use this procedure after the skill source merges. Follow the
[migration and acceptance gates](migration.md) for authorization and testing.

1. Inventory both personal roots, each managed workflow installation (including
   active worktrees), and each account with an uploaded skill. Record the approved
   targets, current installer transactions and rollback package. Flag mismatched pins, local
   changes and historical snapshots separately.
2. Build twice from the same clean commit with release tags. Verify both packages
   and compare their manifests and upload archives. Record the source commit,
   release stamp, manifest SHA-256 and ZIP SHA-256 separately.
3. Rebuild each [workflow bundle](../development/distribution/README.md) that
   selects the personal skill. Review the step 2 manifest against the approved
   source commit, release stamp and file hashes. Use that verified package for
   `--sage-personal-manifest` and its reviewed digest for `--sage-manifest-sha256`.
   The example still pins the prior release until step 6.
   For a skill-only update, retain the reviewed
   workflow sources and confirm that only the SAGE selection changed. Rehearse
   installation, verification and rollback on copies of each target type.
4. During the authorized upgrade, pause affected workflows. Apply and verify
   the personal packages first. Refresh each workflow plan against the resulting
   inventory, especially when both installers share a skills directory. Review
   any drift before applying. Verify every bundle and run its capability check
   for each supported runtime, then perform live read-only discovery in fresh
   sessions. Record transaction IDs and rollback steps as a new entry in the
   checkout's installation log, `.development-skills/installation-log.md`.
5. Replace the existing skill in each approved Gemini and Claude account with
   the same verified ZIP. Check the saved copy using the host guidance above.
   Record each account separately, including any pending verification.
6. Update the distribution guide's source commit, release stamp and both
   manifest digest occurrences in a follow-up PR. Keep generated packages and
   the local installation log out of Git. Obtain separate merge authorization.

If reverting, restore workflow bundles before personal packages using the
recorded transactions. Restore the prior uploaded copies, add the rollback as a
new entry in the installation log, repeat verification, and reconcile the published pin before resuming affected workflows.

## Later cutover gate

This source change prepares packages and trials only. Active installation, pointer
migration, compatibility retirement, memory edits and live write smoke remain
separate authorizations. See `migration.md` for the concrete preparation boundary.
A source PR can be ready while later acceptance remains pending. Report source
checks, deterministic trials, native host behavior, authenticated reads, live
writes/transfers and actual active installation independently.
