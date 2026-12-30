# Host runtime guidance

This skill uses plain Markdown and relative references; it does not depend on
a callable Skill tool, Claude-only shell APIs, assumed PlanMode transitions,
or a fixed filesystem root. Install the complete folder so every relative
reference resolves; a partial installation is not a valid consumer. Read a
reference only when [the entry point](../SKILL.md) routes the task to it: a
read-only session that moves no bytes needs neither the writing nor the
transfer reference. Use the current host's available tools. Do not silently
select an older same-named installation on another host.

A host that keeps skills in a managed store with no path on disk still holds the
complete folder; a missing path there is not a broken installation. When the
entry point routes you to a reference, load it through the host's skill-resource
mechanism. If a required reference cannot be loaded, stop the action that depends
on it and report that.

Discover the host's tools as they are now, at the start of the work. Hosts
rename and regroup the tools that reach a server, sometimes from one day to the
next, so a name remembered from another session, host or document is not
evidence that the tool exists or is the right one.

Resolve the requested deployment using configured endpoints and live vault
inventory. Connected local MCP tools do not imply hosted access. When a vault
is absent from one deployment, check every other configured deployment before
reporting it not found. Several deployments can appear under look-alike server
names, and a host may show the same display name for more than one. Identify each
by what its own `list_vaults` returns, never by its name. If those results do not
tell two deployments apart, or both hold the vault the request names, ask which
is meant.

A vault missing from the served list is not always absent, and a vault of the same
name on another deployment is a different vault. When a deployment lists the vault as
unavailable, list once more, since a storage error can clear. If it is still
unavailable, report that and stop work on it; do not switch to a namesake unless the
user chooses it. When a deployment reports an incomplete inventory, the vault may
exist there unlisted: check the other deployments, and if one serves that name, say
what could not be ruled out and confirm it is the vault meant before writing to it.
In neither case create a replacement.

A maintenance surface has no `list_vaults`, so do not pair it with a deployment
by name either. Confirm the pairing with a read-only maintenance call, such as
`get_vault_config`, for a vault that only one deployment's `list_vaults`
returned. If no call settles it, do not use that maintenance surface.

Read the target's live tool contract through the available authenticated
client/API; do not invent signatures, endpoints or credentials. A host may omit
or shorten the tool descriptions it shows. Do not fill the gap by guessing
parameters: read the served contract another way, such as the host's full tool
listing, or the deployment's published API specification if you will call that
API; it does not establish an MCP tool's argument names. If a write's contract
still cannot be verified, stop before the write and report what is missing.
Missing capability blocks its dependent action, not unrelated local work. A
caller workflow's schema/uniqueness requirements remain required; facets do not
substitute for declared schemas or allocation guarantees.

Use the host's execution/file tools for byte movement outside the model stream.
Unless the user names a destination, keep spilled and downloaded files in the
host's workspace or scratch area; never put them in a vault tree or the
installed skill. Respect actual filesystem/network permissions; use the host's
approval mechanism if needed. Prior task authorization does not bypass sandbox
permissions. A permission denial or uncertain result is not a reason to switch to
direct vault-file edits. Preserve useful read-only progress and report the exact
gap.

For long-running tools, await the supported completion mechanism in bounded
intervals and keep the task active until the result or a clear partial status.
Do not assume an unfinished tool call will wake a completed conversation.
Reconcile external writes before retrying; never label dispatch as completion.

A draft readable on one host is not proof of installation or discovery on
another. On each host, verify complete-folder packaging, which installed copy is
selected, actual tool access and fresh host behavior before replacing an
existing consumer dependency. Local fixture trials demonstrate only those tested
decisions, not live service acceptance.
