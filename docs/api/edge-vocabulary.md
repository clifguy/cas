# Edge vocabulary

Use `list_edge_types` or `GET /sage_vaults/{vault_id}/edge-types` to discover the
names a vault accepts, their policies, and whether they allow new writes. The
vocabulary includes standard, auxiliary, and reserved entries. The auxiliary
entries belong to this vault.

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
