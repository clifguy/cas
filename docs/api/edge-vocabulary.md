# Edge vocabulary

Use `list_edge_types` or `GET /sage_vaults/{vault_id}/edge-types` to discover the
names a vault accepts, their policies, and whether they allow new writes. The
vocabulary includes standard, auxiliary, and reserved entries. The auxiliary
entries belong to this vault.

For example, `covers`, `bundles_with` and `instantiated_from` are auxiliary.
A vault can define any subset, including none. Show stored relationships
even when the type is retired. For new writes, check `writable` and use the
returned `resolution_policy`. For `retracts`, supply the source anchor and
the retracted edge ID even though the policy is `none`. Refresh discovery
before retrying a refusal.

| Refusal | What to do |
| --- | --- |
| `undeclared_edge_type` | Check the target vault and the spelling. Ask the owner to declare the type if it belongs there. |
| `retired_edge_type` | Stop new writes. Existing edges remain readable. A refused staging confirmation leaves the candidate in place. |
| `tbd_policy_edge` | The name is reserved. It has no writable policy. |
| `edge_type_in_use` | Resolve the remaining edges, candidates and configuration references before removing the definition. |
| `edge_type_policy_change_refused` | Replace the type using the steps below so existing edges keep their original meaning. |

See the [3.12 release supplement](edge-vocabulary-release-3.12.md) for the
change to previously available names and the limits of rollback.

## Declare or retire an auxiliary type

Set `edge_type_registry.entries` in `create_vault` or `update_vault_config` to
the complete auxiliary set. The update replaces the whole list. To keep the
current definitions during another configuration edit, omit the section.

For each entry, choose an `edge_type` starting with a lowercase letter and
containing at most 64 lowercase letters, digits, and underscores. Describe
what the relationship means from source to target. Choose `none`,
`transitive_source`, `transitive_target`, or `transitive_both` for
`resolution_policy`. The name must be unique in the vault. The `writable`
flag defaults to `true`. Set it to `false` to retire the type. The vault still
returns and traverses existing edges of that type, and callers can delete
them. A new edge or staging candidate receives `retired_edge_type`.

Read `get_vault_config` before editing an existing set. Pass the returned
`config_version` as `expected_config_version` when writing the edited set
back. If the update reports `stale_vault_config`, read the configuration
again and repeat the edit. If the server still serves the old version, call
`reload_vault` before reading it again.

## Change the name or policy of a type in use

1. Add a new type with the wanted name and policy, keeping the old entry.
2. Retire the old type with `writable: false`.
3. Create the replacement edges with `create_edges` and remove each old edge
   with `delete_edge`. Resolve every staged candidate of the old type. A
   candidate that would create a new edge under the retired type must be dismissed.
   Remove or update references in lifecycle transitions and edge inference.
4. Remove the old entry once its edges, staged candidates, and configuration
   references are gone. You can remove the final configuration references in
   the same update.

Use `dry_run: true` to get a warning for each auxiliary definition whose
uses block removal or a policy change. A write returns the first refusal by
edge-type name. The refusal identifies the type, counts its edges and
staged candidates, and lists configuration references. A policy-change
refusal also reports both policies. Force does not override either refusal.

## Infer edges during ingestion

Declaring an auxiliary type does not create edges. To infer it, add a rule for
that type in `edge_inference.tier_assignments`. Both `filename_code_match` and
`identifier_mention` use the assigned type. Tier 1 writes an ordinary edge with
the type's policy and uses each required endpoint as its own anchor. Tier 2
stages a candidate. Tier 3 leaves the relationship for manual creation. An
`identifier_mention` rule assigned to tier 2 now stages the relationship, and
a rule assigned to tier 3 no longer creates it automatically. The same applies
to rules for `references`.

The built-in filename match stages `covers` at tier 2 only in vaults that define
it as writable. An undefined or retired `covers` produces no candidate or warning
from the built-in rule. Declare `covers` to receive suggestions. By default,
the 3.12 conversion added `covers` only to vaults that already stored, staged,
or referenced that name. Operators could also request it with `--define covers`.

A configured filename rule for `covers` replaces the built-in rule and uses
its configured tier.
A rule skipped for an unsupported selector does not replace the built-in rule.

An unimplemented selector makes the whole rule skip with a warning. A
configuration with conflicting tiers withholds inference for that type and
continues with other types. Batch rule warnings carry an empty source and target
when the planner skipped the rule before identifying any pair.

Version-chain inference still writes `supersedes` at tier 1, or stages it at tier
2 when chain repair would remove an edge that is not a version-chain edge. The
configured tier for `supersedes` has no effect. Confirming a staged `supersedes`
returns `invalid_parameter` and keeps the candidate. Dismiss it and use
`update_lifecycles` to supersede the predecessor. When confirmation refuses a candidate with
`retired_edge_type` or `undeclared_edge_type`, the candidate remains available
for dismissal.

The `infer_edges` switch controls only the order-sensitive
`version_chain` and `filename_code_match` batch comparisons. Configured
identifier-mention rules always run during indexing on batch and single
ingest. No request can opt out. Read mention edges or candidates after
the response. The batch summary excludes them.

Mention rules run each time you index a document, including on ingest, forced
re-ingest and `recompute_pipeline`. Each new version counts as a new source.
A tier 2 rule stages a candidate only if no edge with the same source, target
and type exists. Confirming a candidate or creating the edge by hand keeps
the rule from staging it again. If the rule still matches the next time you
index the source, a dismissed candidate returns, a deleted tier 1 edge is
written again and a deleted confirmed edge returns as a candidate. To stop
inferring a mention, change the rule or the document's text. A `retracts`
edge from the source hides a mention edge from traversals that start in the
source's version chain. The retracted edge stays in storage, so indexing that
version again leaves it in place. A later version gets its own mention edge.
