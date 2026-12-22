---
name: cohort
description: Route explicitly authorized CAS cohort work (plan, run or land a group of related tickets) to the project-owned procedure.
metadata:
  version: 1.0.0
---

# CAS cohort

Distribution source entry point.
Before any handoff, read the shared bundle's `project-policy/references/cohort-launch.md` and
enforce it for `cohort plan <tickets>`, `cohort run <cohort-dir>` and
`cohort land <cohort-dir>`. Preserve the owner's phase and arguments, including when the
transitional `batch` spelling routed here. Only the owner starts a phase. A refused launch
check stops the phase before any effect.
Resolve the intended project root, then read the compatible shared project-policy
skill and resolve operation `cohort`.
Require a selected, required binding with responsibility `cohort-procedure`
pointing to `docs/development/operations/cohort.md`, resolved from that project root.
Read that complete canonical procedure, its templates and its runtime/dependency
references, then run the requested phase: `plan`, `run` or `land`.
Select the actual executing host through
`docs/development/operations/references/runtime.md`, using the selected complete
shared bundle; installation layout does not choose the host adapter.
Missing binding, procedure, authority or capability halts before probes or dispatch
with the missing item and needed configuration named. Do not use this source file
as implicit activation or fall back to a historical installed procedure.
