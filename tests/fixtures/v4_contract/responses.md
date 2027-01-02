# SAGE v4 response examples

Bodies of the operations, other than ingest, whose response differs from v3. Each v4 body is the same on REST and MCP. Values are invented, and `"..."` stands for fields left out.

## `list_vaults`

Short form. v3 REST always returned the long form, with `id` for `vault_id`.

```json
{"vaults": [{"vault_id": "policies", "name": "Policies", "description": "Current policies", "document_count": 120}],
 "count": 1, "unavailable_vaults": [], "inventory_complete": true,
 "read_meta": {"success": true, "body_present": false, "server_build": "4.0.0+0000000"}}
```

With `response_mode: full`, each row also has `doc_types`, `lifecycle_states`, `adapters` and `projects`, in their v3 form.

## `create_vault`

v3 MCP returned `vault_id`, `name`, `storage_root` and the submitted `config`. v3 REST returned this row with `id`.

```json
{"vault_id": "policies", "name": "Policies", "document_count": 0,
 "doc_types": ["..."], "lifecycle_states": ["..."], "adapters": ["..."], "projects": []}
```

## `get_vault_config`

v3 had no `config_sections`, `doc_type` or `read_meta`. With `doc_type: policy`:

```json
{"doc_type_definition": {"value": "policy", "label": "Policy", "description": "An adopted policy",
  "source_types": null, "metadata_schema": {"...": "..."}},
 "config_version": "7",
 "read_meta": {"success": true, "body_present": false, "server_build": "4.0.0+0000000",
               "vault_config_fingerprint": "sha256:..."}}
```

## `list_staging_edges`

v3 MCP added `vault_id` and `status`. The edge's fields were `id` and `inference_evidence`.

```json
{"items": [{"staging_edge_id": "se_1", "source_id": "11aa22bb_form", "target_id": "33cc44dd_policy", "edge_type": "covers",
   "rationale": "Filename code HR-12", "confidence_tier": 2, "created_at": "2027-02-01T12:00:00Z"}],
 "count": 1, "read_meta": {"...": "..."}}
```

## `update_staging_edge`

v3 returned `{"confirmed": true, "staging_edge_id": ..., "production_edge_id": ...}` or `{"dismissed": true, "staging_edge_id": ...}`.

```json
{"status": "confirmed", "staging_edge_id": "se_1", "edge_id": "e_9"}
```

```json
{"status": "dismissed", "staging_edge_id": "se_1"}
```

## `list_pending_metadata`

v3 REST had no `count`. v3 MCP added `count`, `vault_id` and `status`.

```json
{"items": [{"document": {"document_id": "55ee66ff_leave_policy", "...": "..."}, "extracted_fields": {"version_label": {"value": "v1", "source": "filename"}}}],
 "count": 1, "total_available": 14, "limit": 1, "offset": 0, "response_mode": "full", "read_meta": {"...": "..."}}
```

## `list_directory`

v3 rows had `file_hash` and `parsed_metadata`, with `date` and `version` inside it. Fields with no value are left out, which v3 MCP did not do.

```json
{"files": [{"file_path": "/home/user/leave-v2.md", "sha256": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
   "source_modified_at": "2027-02-01T12:00:00Z", "source_type": "markdown",
   "metadata": {"title": "Leave Policy", "version_label": "v2"}, "sage_status": "new"}],
 "warnings": [], "truncated": false, "read_meta": {"...": "..."}}
```

## `read_projection`

Unchanged on MCP except that `content_size` becomes `size_bytes`. On REST, `write_to_path` now gives:

```json
{"document_id": "33cc44dd_travel_policy", "title": "Travel Policy", "lifecycle_status": "active", "source_path": "imports/travel-policy.docx",
 "written_to": "/home/user/travel.txt", "size_bytes": 5120, "read_meta": {"...": "..."}}
```

## `recompute_abstract`

v3 returned status `reabstract_started`, and MCP times ended in `+00:00`.

```json
{"status": "recompute_abstract_started", "document_id": "33cc44dd_travel_policy", "dispatched_at": "2027-02-01T12:00:00Z"}
```

## `recompute_skipped_vault_abstracts`

v3 REST returned only an event stream. v3 MCP returned this report with `reabstracted_count`.

```json
{"vault_id": "policies", "recomputed_count": 3, "skipped_pdf_count": 0, "no_readable_text_count": 0, "failed_count": 1,
 "entries": [{"document_id": "55ee66ff_leave_policy", "message": "The model did not respond.", "...": "..."}]}
```
