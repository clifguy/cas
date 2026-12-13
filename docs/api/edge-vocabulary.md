# Discovering relationships in a SAGE vault

Use `GET /sage_vaults/{vault_id}/edge-types` or the ordinary MCP tool
`list_edge_types(vault_id)`. Read `entries` on the response. A catalog of
stored edges cannot tell you about names with no instances. Cache by
deployment, vault and configuration fingerprint. Refresh on a vault switch,
configuration change or refusal.

For example, one entry in a purchasing vault might be

```json
{
  "edge_type": "bills_for",
  "origin": "auxiliary",
  "description": "Source bills for the target purchase.",
  "resolution_policy": "transitive_source",
  "writable": true
}
```

In this example the invoice is the source. Supply its document ID in
`source_valid_from_version` and leave the target anchor unset. Another
vault could use the same name with another policy or omit it altogether.

| Policy | Source anchor | Target anchor |
| --- | --- | --- |
| none | absent | absent |
| transitive_source | required | absent |
| transitive_target | absent | required |
| transitive_both | required | required |

The structural exception is `retracts`. Give it the source anchor and
`retracted_edge_id` instead of a target document. Only standard types have
engine behavior. An auxiliary type cannot change lineage or satisfy a
dependency check. Inspect each creation result, since an undeclared or
retired name fails just that item. Never substitute another name.

## Maintenance and compatibility

Maintenance replaces the entire `edge_type_registry` section. Supply
`entries` using the shape above without `origin`. Preview with `dry_run`,
preserve every other entry, apply and read back discovery. A changed policy
applies to future edges. Replaying a successful request with its original
anchors while the name is writable returns the stored edge. To retire a relationship keep its entry and set
`writable` to false. Resolve staged work and configuration references before
removing a definition. Changing meaning calls for a new name.

During replacement the serving vault rejects conflicting writes. A staging
confirmation that returns `edge_definition_busy` (409) leaves its candidate
in staging. Retry confirmation when the update completes. Refresh
discovery before retrying. Quiesce other processes and replicas before
changing definitions. The in-process guard does not coordinate independent
servers. Reconcile warnings about old lifecycle and inference references
before writing the next configuration. Only `supersede` creates `supersedes`.

The six standards are `supersedes`, `merged_from`, `retracts`, `references`,
`depends_on` and `derived_from`. During transition, legacy `covers`,
`bundles_with` and `instantiated_from` remain globally available with both
anchors. Global availability is deprecated. Declare each needed name in
its vault, retaining its meaning and initial policy. The reserved names
`sync_target` and `authoritative_for` remain unavailable for creation.
Reconcile their assignments explicitly. Withdrawal requires a later
release, no earlier than January 31, 2027 and at least 30 days after the
manifest date of the release that publishes this notice.

## Rollout and recovery

A remote configuration write or rollback can finish after a timeout.
Under the single-writer assumption, SAGE can confirm completion when the
saved bytes change from the snapshot to the exact requested result.
Until then the serving process blocks conflicting creates, updates and
reloads for that ID (HTTP 400), plus edge and staging inserts on the old
service. Seeing the old bytes or a missing file does not prove failure.
Graph configuration mutations retry an explicit throttle only.

Quiesce other writers and check the remote operation before retrying.
After the expected change appears, reconcile the saved declaration and
reload it, apply a corrected configuration, or retry creation if absent
from the registry. An in-memory vault requires a configuration update.
If the request never committed or wrote identical bytes, confirm it is
no longer in flight with the storage operator, reconcile the declaration
and then restart. The pending state is process-local. Do not restart or
fail over while the request can still complete. Verify discovery before
resuming writes.

Keep `vault.id` aligned with the vault's directory or document-store key.
Startup skips a mismatched declaration. Reload refuses an identity change
and keeps the current services. Within one process, a second creation for
an ID already being created returns HTTP 409 (`vault_already_exists`).
Check the registry after the first request finishes before retrying.

Startup checks stored and staged names before serving a vault. If an
external edit removed a required definition, restore it from the last
compatible configuration, using `writable: false` for retired names.
The three optional names stay available through the legacy default during
transition. If an offline edit drops their local declarations, stored rows
retain their policies, but new writes use the legacy default. Keep explicit
retired declarations to prevent new writes.
Reconcile old lifecycle and inference settings before previewing or
applying any configuration update. Validation covers the whole result.

Inventory stored and staged rows, inference assignments, lifecycle rules
and dependent clients even for empty vaults. Rehearse migration on copies.
Deploy compatible readers first. Verify inference, staging promotion and
the application against discovery on both deployments before allowing new
names. Leave declarations absent until those checks pass. Then exercise
create, filter, traverse, retract, restart, isolation and rollback in the
designated test vaults. Record the manifest release date and per-vault
evidence before wider use.

Before novel rows exist, reverse unused declarations and verify the old
inventory before reverting readers. Once any novel production or staged
row exists, retain compatible readers and definitions. Stop producers,
retire affected names and roll forward, or recover a coordinated snapshot
of data and configuration after reconciling intervening writes. An old
reader can reject a row it cannot decode.
