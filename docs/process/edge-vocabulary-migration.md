# Edge vocabulary inventory and migration

Use this procedure to prepare cutover evidence. Confirm the release vocabulary and the compatible application reader before rehearsing the cutover. Rehearse against representative copies, then repeat the evidence capture for each vault immediately before cutover. The migration script writes local JSON exports. The release's config loader and authorized deployment procedure govern live configuration changes.

## Inventory

1. Resolve the two deployments independently. Record the served builds and the complete vault lists from the local SAGE server and the hosted SAGE server. Use each deployment's vault IDs. Refresh the served tool contracts and collect the complete configuration for each vault, including inference assignments, lifecycle states and transitions.
2. Count stored edges by type. When collecting through search, enumerate every page with `target="edges"` and `mode="catalog"`. Compare the counts by type to the deployment's available totals and inspect any pagination or visibility gaps. Include edges attached to terminal documents. Count a row as historical when either endpoint holds a terminal state applicable to its document type. A historical row also counts as stored. Read staging separately, including candidates whose type would no longer be writable.
3. Check known producers and consumers against each vault. Include filename batch inference, identifier-mention inference and backfills, lifecycle transitions, staging promotion, and application or automation link callers. Record source and applicability evidence, including rules and callers that have produced zero rows. A confirmed use of the legacy implicit workflow-to-content matcher belongs in `legacy_filename_code_match`. The preview proposes an explicit Tier 2 `covers` rule in that case so the effective vocabulary can preserve the behavior.
4. Record which observations are complete. Partial exports support a preview. Apply and verification require full row evidence for production and staging. A tool catalog that supplies endpoint IDs and edge types cannot prove anchors, frozen policies or provenance. Acquire full row evidence through the authorized deployment procedure. Use the database capture command below only with an approved isolated copy.

Use one JSON input per vault. Include `deployment`, `vault_id`, the raw `config`, `edges` with `{"stored": N, "historical": N}` per type, `staging` with a count per type, and `callers` with evidence strings per type. Include `coverage` with booleans for `configuration`, `stored`, `historical`, `staging`, `callers`, and `row_readback`. Keep unavailable counts absent or set an unknown historical count to null. Include `declarations` if the configuration already has mapped vocabulary entries. Each entry carries `name`, `origin`, `description`, `resolution_policy`, and `write_available`. This is the inventory export format. Map entries to the verified release contract during integration.

For a rehearsal, include a `copy_binding` object with `scope: isolated_copy`, `deployment` and `vault_id` matching the source inventory, and the copy's literal `database` and `schema` names. Verify the binding against the copy's restore record. The database snapshot command requires the matching schema and a connection string from `SAGE_MIGRATION_READ_DSN`. It verifies the connected database before reading rows. It reads complete production and staging rows in a read-only, repeatable-read transaction. Its JSON output includes IDs, endpoints and endpoint states, anchors, frozen policies, valid-until and retraction fields, rationale, synchronization provenance, and attribution. Keep these exports in the operator's access-controlled location.

```sh
.venv/bin/python scripts/migrate_edge_vocabulary.py capture vault-context.json \
  --schema observed_vault_schema --output vault-before.json
.venv/bin/python scripts/migrate_edge_vocabulary.py preview vault-before.json \
  --output vault-plan.json
```

## Rehearsal and reconciliation

Check that `config.edge_inference.tier_assignments` is a list. An explicit empty list preserves the legacy default. If the list is missing or malformed, preview reports incomplete configuration coverage. Preserve the original export, verify the intended assignments with the vault owner and preview a corrected copy. Use JSON booleans for `write_available` and numbers for tiers. The script treats `1` and `1.0` as equivalent tiers and rejects `true` in their place.

Inspect counts, source evidence, proposed declarations and inference assignments. For legacy vaults with no supersedes assignment or version_chain rule, the preview makes the implicit Tier 1 version_chain rule explicit. Keep explicit manual assignments intact. Until a registry is supplied, the built-in version and workflow rules keep running when an automatic assignment of their type has no usable rule, so the preview reports those assignments as conflicts. Resolve conflicting tiers, unsupported filename settings, an automatic supersedes assignment with no version_chain rule and any conflict between the legacy matcher claim and configured covers behavior before applying. Compare actual version and workflow plans before and after switching registries, even where no auxiliary declarations are needed. The three legacy auxiliary types start with `transitive_both` when they require declarations. Resolve conflicting declarations with the vault owner. Reserved `sync_target` and `authoritative_for` references require an explicit disposition. Preserve the original configuration and the owner's resolution in the evidence record, refresh the observations after disposition, and create a fresh preview. The script refuses to apply while those references remain unresolved.

```sh
.venv/bin/python scripts/migrate_edge_vocabulary.py apply \
  vault-before.json vault-plan.json --output vault-candidate.json
.venv/bin/python scripts/migrate_edge_vocabulary.py apply \
  vault-candidate.json vault-plan.json --output vault-reapplied.json
cmp vault-candidate.json vault-reapplied.json

.venv/bin/python scripts/migrate_edge_vocabulary.py capture vault-candidate.json \
  --schema observed_vault_schema --output vault-readback.json
.venv/bin/python scripts/migrate_edge_vocabulary.py verify \
  vault-readback.json vault-plan.json --output vault-reconciliation.json

.venv/bin/python scripts/migrate_edge_vocabulary.py rollback \
  vault-readback.json vault-plan.json --output vault-restored.json
```

The example reuses the candidate export to rehearse graph preservation on the copy. For actual cutover, build the readback context from the freshly served configuration and map the observed vocabulary entries into it before comparing against the approved plan. An export containing the proposed declarations alone does not establish that the service loaded them.

Read the reconciled file and check that its inventory and graph digest agree with the preview. The digest covers every captured production and staging field and compares IDs independently of row enumeration order. Check that a vault with no declarations to migrate returns the same input data and that active standard inference still behaves as configured. Exercise workflow-to-content inference with and without a declaration, a staged refusal followed by dismissal, promotion with the current policy, and a replay over a curated natural-key match.

For cutover, retain the per-deployment inventory, each approved preview and disposition, release reader compatibility results, pre-change configuration, post-change configuration readback, graph reconciliation, and rehearsal rollback. Complete the compatible reader rollout before enabling writes with new names. Freeze writes or use the deployment's approved cutover window for comparable before and after captures. If configuration, caller evidence or graph observations change after preview, capture again and obtain a refreshed preview. If the live readback disagrees, halt cutover and use the release procedure with the retained previous configuration. The local rollback refuses changed evidence and restores only the candidate export's declarations and appended inference assignments. Stored rows require separate recovery if any were changed outside this procedure.
