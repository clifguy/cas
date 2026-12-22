# Claude Code specialized workflow mechanics

First execute the selected complete shared bundle's
`project-policy/references/claude-workflow-runtime.md`. The common
[runtime contract](runtime.md) and canonical operation retain all policy obligations.
A guide-selected `.agents/skills` layout does not select Codex tools.

## Execution and waiting

Use the exposed Claude Code shell/execution tool with the explicit absolute worktree.
For long-running local watcher processes use the host's supported background/session
facility only when its actual contract exposes one; retain its handle and obtain
terminal completion through the supported status/output mechanism. Do not invent
TaskOutput, assume a background argument, or translate Codex tools. A supported bounded
foreground poll is acceptable; preserve the same single deadline across invocations,
pass required values explicitly, and keep waits at most 60 seconds. If neither safe
waiting nor cancellation is available, park the affected operation before dispatch.
Cancellation stops only the local watcher; do not cancel remote CI or deployment.

## Cohort worker and dispatched contexts

The cohort worker is the Claude Code session in which the owner typed `cohort run <cohort-dir>`
(or `/cohort run <cohort-dir>`, the same command through the skill); it builds every slice
itself. Keep it in one session for the whole run and resume from the ledger after compaction.
Dispatch the pre-launch checker and reviewers through the actually exposed independent Agent
mechanism with a fresh context and only the scope the cohort procedure gives them. Verify the
host supports no inherited author history; a conversation fork or a claim in the prompt does not
prove it. Retain the returned handle and await actual terminal completion using supported
facilities. Never invent resume or stop arguments; if a handle cannot be continued, retain
partial evidence and dispatch a fresh context for the same scope. When the run redirects a cache
(only one whose default location is not writable), set that variable in each shell invocation,
since shell state does not carry between calls.

## Reviewers

Use the matching registered reviewer definition from the selected shared bundle and
its Claude adapter. Verify definition registration and actual independent dispatch.
Keep requested model/effort/isolation and observed settings separate. Missing required
registration or unsupported configuration blocks review pending an explicit owner
alternative. Do not silently use an implementation worker as an independent reviewer.
