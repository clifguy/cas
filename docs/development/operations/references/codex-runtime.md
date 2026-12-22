# Codex specialized workflow mechanics

First execute the selected complete shared bundle's
`project-policy/references/codex-workflow-runtime.md`. The common
[runtime contract](runtime.md) and canonical operation retain all policy obligations.

## Execution and waiting

Anchor each execution to the exact absolute worktree using `workdir` or `git -C`.
Long commands may return an execution session id: poll with the exposed session
continuation tool until terminal completion. A function-cell wait accepts only its
own running cell id. Keep waits bounded to 60 seconds and retain the single operation
deadline. Do not assume ending a turn schedules a wakeup. Stop the local watcher on
cancellation; remote CI/deployment cancellation requires separate authorization.

## Cohort worker and dispatched contexts

The cohort worker is the Codex session in which the owner typed `cohort run <cohort-dir>`; it
builds every slice itself and does not end its turn while a slice is in progress. Dispatch the
pre-launch checker and reviewers with `collaboration.spawn_agent`, `fork_turns="none"`, a
descriptive task name and the exact scoped prompt as `message`. Record the returned agent id;
use exposed collaboration status/wait tools and retain terminal completion. Send a focused
continuation through `followup_task` only when supported. Set the cache root inside the
sandbox's writable roots. When the run redirects a cache (only one whose default location is not
writable), set that variable on every execution.

## Reviewers

Implementation defaults do not configure independent reviewers. Apply the shared
bundle's `project-policy/references/model-defaults.md` for the review role; the author's own
model and effort do not change that selection. Record requested and observed settings
separately; unavailable required capability blocks review pending an owner alternative.
