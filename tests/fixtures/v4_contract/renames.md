# SAGE v4 rename list

Names that v4 changes, and what to use instead. [The vocabulary table](../../../docs/fs/vocabulary.yaml) holds the same names, and a test compares the two.

**Send** is an argument: the server refuses the old name. Some MCP clients drop unknown arguments before sending, and then the call runs without it. **Read** is a response field: a caller still reading the old name gets nothing and **no error**.

## Operations and tools

| v3 | v4 |
|---|---|
| `ingest_document`, `bulk_ingest_document` | `ingest_documents` |
| `bulk_ingest_document_upload` | `ingest_documents_upload` |
| `recompute_deferred_vault_abstracts` | `recompute_skipped_vault_abstracts` |
| `confirm_staging_edge`, `dismiss_staging_edge` | `update_staging_edge` |
| `infer_edges` argument of bulk ingest | Split: `succession: infer` on each file, and `infer_filename_edges` for the call |
| `maint_*` names | The same name without `maint_` |

## REST paths

`{v}` is `/sage_vaults/{vault_id}`. `{d}` is `{v}/documents/{document_id}`.

| Operation | v3 | v4 |
|---|---|---|
| `search` | `{v}/discover` | `{v}/search` |
| `verify_hashes` | `{v}/hash-check` | `{v}/verify-hashes` |
| `get_filename_metadata` | `{v}/parse-filename` | `{v}/filename-metadata` |
| `recompute_abstract` | `{d}/reabstract` | `{d}/recompute-abstract` |
| `recompute_views` | `{v}/refresh-views` | `{v}/maintenance/recompute-views` |
| `verify_vault_retrieval` | `{v}/eval-retrieval` | `{v}/maintenance/verify-retrieval` |
| `verify_vault_drift` | `{v}/maintenance/detect-drift` | `{v}/maintenance/verify-drift` |
| `recompute_deferred_vault_abstracts` | `{v}/maintenance/reabstract-deferred` | `{v}/maintenance/recompute-skipped-abstracts` |
| `list_directory` | `/app/scan` | `{v}/list-directory` |
| `bulk_ingest_document_upload` | `{v}/documents:batch` | `{v}/documents:upload` |

## Arguments (send)

| v3 | v4 | Where, by v3 name |
|---|---|---|
| `start_id` | `document_id` | `TraverseRequest.start_id`, `traverse.start_id` |
| `doc_id` | `document_id` | `BulkLifecycleItem.doc_id`, `BulkMetadataItem.doc_id`, `chain.doc_id`, `get_document.doc_id`, `list_headings.doc_id`, `read_projection.doc_id`, `read_section.doc_id`, `update_lifecycles.items.doc_id`, `update_metadata.items.doc_id` |
| `edge_id` | `staging_edge_id` | `update_staging_edge?edge_id`, `confirm_staging_edge?edge_id`, `dismiss_staging_edge?edge_id`, `update_staging_edge.edge_id` |
| `version` | `version_label` | `BatchIngestParsedMetadata.version`, `ParsedMetadata.version`, `bulk_ingest_document.files.parsed_metadata.version` |
| `expected_version` | `expected_version_token` | `BulkMetadataItem.expected_version`, `UpdateMetadataRequest.expected_version`, `update_metadata.items.expected_version` |
| `expected_head_version` | `expected_head_version_token` | `IngestRequest.expected_head_version`, `ingest_document.expected_head_version` |
| `source_valid_from_version` | `source_valid_from_version_id` | `BulkLinkItem.source_valid_from_version`, `LinkRequest.source_valid_from_version`, `create_edges.items.source_valid_from_version` |
| `target_valid_from_version` | `target_valid_from_version_id` | `BulkLinkItem.target_valid_from_version`, `LinkRequest.target_valid_from_version`, `create_edges.items.target_valid_from_version` |
| `synced_from_version` | `synced_from_version_id` | `BulkLinkItem.synced_from_version`, `LinkRequest.synced_from_version`, `create_edges.items.synced_from_version` |
| `date` | `document_date` | `BatchIngestParsedMetadata.date`, `ParsedMetadata.date`, `bulk_ingest_document.files.parsed_metadata.date` |
| `codes` | `tags` | `BatchIngestParsedMetadata.codes`, `ParsedMetadata.codes`, `bulk_ingest_document.files.parsed_metadata.codes` |
| `parsed_metadata` | `metadata` | `BatchIngestFileMetadata.parsed_metadata`, `IngestFileItem.parsed_metadata`, `bulk_ingest_document.files.parsed_metadata` |
| `metadata` | `request` | `bulk_ingest_document_upload.metadata` |
| `source` | `file_path` | `IngestRequest.source`, `SourceFileRestoreRequest.source`, `ingest_document.source`, `restore_vault_source_file.source` |
| `config` | `adapter_config` | `IngestRequest.config`, `ingest_document.config` |
| `depth` | `max_depth` | `TraverseRequest.depth`, `traverse.depth` |
| `min_relevance` | `min_relevance_score` | `DiscoverRequest.min_relevance`, `search.min_relevance` |

## Response fields (read, silent)

| v3 | v4 | Where, by v3 name |
|---|---|---|
| `start_id` | `document_id` | `TraverseResponse.start_id` |
| `id` | `document_id` | `Document.id`, `DocumentSummary.id`, `DocumentSummaryLight.id`, `ChainEntry.id` |
| `id` | `vault_id` | `VaultSummary.id`, `UnavailableVault.id` |
| `id` | `edge_id` | `Edge.id` |
| `id` | `staging_edge_id` | `StagingEdge.id` |
| `source` | `source_id` | `EdgeWarning.source` |
| `target` | `target_id` | `EdgeWarning.target` |
| `version` | `version_label` | `ParsedMetadata.version` (from `list_directory`) |
| `recorded_version_id` | `synced_from_version_id` | `DriftEntry.recorded_version_id` |
| `source_valid_from_version` | `source_valid_from_version_id` | `Edge.source_valid_from_version`, `EdgeHit.source_valid_from_version` |
| `target_valid_from_version` | `target_valid_from_version_id` | `Edge.target_valid_from_version`, `EdgeHit.target_valid_from_version` |
| `synced_from_version` | `synced_from_version_id` | `Edge.synced_from_version` |
| `valid_until_version` | `valid_until_version_id` | `Edge.valid_until_version` |
| `tombstone_version` | `valid_until_version_id` | `ResolutionPathEntry.tombstone_version` |
| `anchor_version` | `anchor_version_id` | `ResolutionPathEntry.anchor_version` |
| `date` | `document_date` | `ParsedMetadata.date` (from `list_directory`) |
| `codes` | `tags` | `ParsedMetadata.codes` (from `list_directory`), `ParseFilenameResponse.codes` |
| `parsed_metadata` | `metadata` | `ScanResultResponse.parsed_metadata` |
| `inference_evidence` | `rationale` | `StagingEdge.inference_evidence` |
| `source` | `file_path` | `UploadRecipeItem.source` |
| `file_hash` | `sha256` | `ScanResultResponse.file_hash` |
| `content_hash` | `sha256` | `DocumentWithContent.content_hash`, `DownloadRecipe.content_hash` |
| `source_hash` | `source_content_hash` | `CoverageManifest.source_hash`, `ProcessingIdentity.source_hash` |
| `token` | `transfer_token` | `UploadRecipeItem.token`, `DownloadRecipe.token` |
| `size` | `size_bytes` | `TransferUploadResult.size`, `UnreferencedSourceFile.size` |
| `content_size` | `size_bytes` | `DocumentWithContent.content_size`, `DownloadRecipe.content_size`, `ReadProjectionResponse.content_size` |
| `chunk_count` | `section_count` | `ReadSectionResponse.chunk_count` |
| `matched_chunk_count` | `matched_section_count` | `DiscoverHit.matched_chunk_count` |
| `chunk_content` | `hit_text` | `DiscoverHit.chunk_content` |
| `length` | `count` | `ChainResponse.length` |
| `total_length` | `total_available` | `ChainResponse.total_length` |
| `total_documents` | `document_count` | `VaultStatsResponse.total_documents` |
| `pending_edge_count` | `staging_edge_count` | `HealthIndicators.pending_edge_count` |
| `total_edges` | `edge_count` | `VaultStatsResponse.total_edges` |
| `failed_ingestion_count` | `failed_pipeline_count` | `HealthIndicators.failed_ingestion_count` |
| `deferred_abstract_count` | `skipped_abstract_count` | `HealthIndicators.deferred_abstract_count` |
| `reabstracted_count` | `recomputed_count` | `ReabstractReport.reabstracted_count` |
| `preview_edge` | `preview` | `UnlinkResponse.preview_edge` |
| `error` | `message` | `ReabstractProgressEvent.error` |
| `error_message` | `message` | `ReabstractReportEntry.error_message` |
| `error` | `code` | The code of a refused item in `update_metadata`, `update_lifecycles` and `create_edges`, and every MCP refusal |
| `production_edge_id` | `edge_id` | `update_staging_edge`, when confirmed |
| `confirmed`, `dismissed` | `status` | `update_staging_edge` |

## Fields inside a refusal's `detail` (read, silent)

| v3 | v4 | Where, by v3 name |
|---|---|---|
| `candidate_ids` | `candidate_document_ids` | `RestoreTargetUnresolvedErrorDetail.candidate_ids` |
| `unmatched_ids` | `unmatched_document_ids` | `DocumentScopeUnmatchedErrorDetail.unmatched_ids` |
| `edge_id` | `staging_edge_id` | `StagingEdgeNotFoundErrorDetail.edge_id` |
| `expected_version` | `expected_version_token` | `StaleReadErrorDetail.expected_version` |
| `expected_head_version` | `expected_head_version_token` | `StaleChainHeadErrorDetail.expected_head_version` |
| `current_version` | `current_version_token` | `StaleReadErrorDetail.current_version` |
| `current_head_version` | `current_head_version_token` | `StaleChainHeadErrorDetail.current_head_version` |
| `synced_from_version` | `synced_from_version_id` | `SyncedFromVersionNotInSourceChainErrorDetail.synced_from_version` |
| `current_state` | `lifecycle_status` | `InvalidLifecycleTransitionErrorDetail.current_state`, `LifecycleStateNotApplicableErrorDetail.current_state`, `SupersedeTargetNotActiveErrorDetail.current_state`, `SupersedesEdgeExistsErrorDetail.current_state` |
| `source` | `file_path` | `RelocationSourceUndeliveredErrorDetail.source`, `RestoreSourceNotAbsoluteErrorDetail.source`, `SourceDigestMismatchErrorDetail.source`, `SourceFileNotFoundErrorDetail.source` |
| `source_path` | `file_path` | `SourceUnreadableErrorDetail.source_path` |
| `content_hash` | `sha256` | `RestoreTargetUnresolvedErrorDetail.content_hash` |
| `delivered_content_hash` | `delivered_sha256` | `RestoreProvenanceMismatchErrorDetail.delivered_content_hash` |
| `staged_count` | `staging_edge_count` | `EdgeTypeInUseErrorDetail.staged_count`, `EdgeTypePolicyChangeRefusedErrorDetail.staged_count` |
| `start_time` | `started_at` | `ReabstractAlreadyInFlightErrorDetail.start_time`, `ReabstractDocumentAlreadyInFlightErrorDetail.start_time`, `RecomputePipelineAlreadyInFlightErrorDetail.start_time`, `VaultMigrationInFlightErrorDetail.start_time` |
| `recognized` | `valid_keys` | `MisplacedFiltersErrorDetail.recognized`, `MisplacedMetadataErrorDetail.recognized`, `MisplacedTopLevelFieldErrorDetail.recognized`, `UndeclaredKeyErrorDetail.recognized` |
| `valid_params` | `valid_keys` | `UnknownParameterErrorDetail.valid_params` |
| `accepted` | `valid_keys` | `MissingDocumentIdentifierErrorDetail.accepted` |
| `valid_types` | `valid_values` | `InvalidDocTypeErrorDetail.valid_types` |
| `valid_modes` | `valid_values` | `InvalidModeErrorDetail.valid_modes` |
| `tool` | `operation` | `MissingDocumentIdentifierErrorDetail.tool`, `UnknownParameterErrorDetail.tool` |
| `operation` | `store_operation` | `StorageQueryFailedErrorDetail.operation`, `VaultSourceStoreRefusedErrorDetail.operation`, `VaultSourceStoreUnavailableErrorDetail.operation` |

## Arguments that move into a `files` entry

These described the one file in `ingest_document`. In v4 each goes inside that file's entry in `files`. REST refuses them at the top level as unknown arguments. The MCP tool refuses the v4 names there with the code shown. A call with no `files` is refused whatever else it carries.

| v3 argument | v4 place | Refused on MCP with |
|---|---|---|
| `source` | `files[].file_path` | Not published at the top level |
| `transfer_token` | `files[].transfer_token` | Not published at the top level |
| `config` | `files[].adapter_config` | `misplaced_file_option` |
| `expected_head_version` | `files[].expected_head_version_token` | `misplaced_file_option` |
| `metadata`, `tier3_metadata`, `source_type`, `sha256`, `relocated_from`, `predecessor_id`, `force`, `document_id` | The same name in `files[]` | `misplaced_file_option` |

The new options `predecessor_file_key` and `succession` are refused there in the same way. `title`, `version_label`, `project`, `doc_type`, `authority_scope`, `document_date` and `tags` go in `files[].metadata`, and are refused with `misplaced_metadata` as in v3.

## Removed response fields (silent)

| v3 | Use instead |
|---|---|
| `metadata_pending` | Count results with `metadata_confirmed: false` |
| `abstracts_deferred` | Each document's `pipeline_status`, once it is final |
| `duplicate_of` | `results[].error`, code `duplicate_content`, `detail.existing_document_id` |
| The other counts in the batch ingest summary | `results`, `success_count`, `error_count` |
| `errors[]` in the batch ingest summary | `results[].error` |
| `predecessor_id`, `would_supersede` and `dry_run` in an ingest preview | `predecessor_id` on the result, `dry_run` on the response |
| Top-level `pipeline_status` from single ingest | `results[0].document.pipeline_status` |
| `status`, `vault_id` from MCP `list_staging_edges` and `list_pending_metadata` | `count` or `total_available` |
| `stage` and the text in `error`, in ingest progress events | `status`, and the refusal object in `error` |
| `storage_root`, `config` from MCP `create_vault` | `get_vault_config` |
| `cleanup_older_than_days` from `optimize_vault_content_store` | Nothing. It had no effect |

## Error codes (silent)

| v3 | v4 |
|---|---|
| `reabstract_document_already_in_flight` | `recompute_abstract_already_in_flight` |
| `reabstract_requires_recompute` | `recompute_abstract_requires_pipeline` |
| `reabstract_already_in_flight` | `recompute_skipped_vault_abstracts_already_in_flight` |
| `expected_head_version_requires_predecessor` | `expected_head_version_token_requires_predecessor` |
| `synced_from_version_not_in_source_chain` | `synced_from_version_id_not_in_source_chain` |
| `batch_upload_too_large` | `upload_too_large` |
| `local_profile_only` | `caller_filesystem_unavailable` |

No longer returned: `empty_file_list`, `invalid_batch_metadata`, `ambiguous_document_identifier`.

## Other values (silent)

| v3 | v4 | Where |
|---|---|---|
| `reabstract_started` | `recompute_abstract_started` | `ReabstractStartedResponse.status` |
| `expected_head_version` | `expected_head_version_token` | `UploadRecipeItem.dry_run_validated` |
| `source_valid_from_version` | `source_valid_from_version_id` | `ResolutionPathEntry.anchor_field` |
| `target_valid_from_version` | `target_valid_from_version_id` | `ResolutionPathEntry.anchor_field` |
| `completed`, `failed` | `success`, `error` | `ProgressEvent.status` from ingest |
| `synced_from_version` | `synced_from_version_id` | `detail.fields_set` when an edge type does not accept it |

## Schema names

These matter only to generated clients.

| v3 | v4 |
|---|---|
| `DiscoverRequest` | `SearchRequest` |
| `DiscoverResponse` | `SearchResponse` |
| `DiscoverHit` | `SearchHit` |
| `HashCheckRequest` | `VerifyHashesRequest` |
| `HashCheckMatch` | `VerifyHashesMatch` |
| `HashCheckResponse` | `VerifyHashesResponse` |
| `ParseFilenameRequest` | `FilenameMetadataRequest` |
| `ParseFilenameResponse` | `FilenameMetadata` |
| `ReabstractStartedResponse` | `RecomputeAbstractResponse` |
| `RefreshViewsResponse` | `RecomputeViewsResponse` |
| `EvalRetrievalResult` | `VerifyRetrievalResponse` |
| `BulkLinkRequest` | `CreateEdgesRequest` |
| `BulkLinkItem` | `CreateEdgesItem` |
| `BulkLinkItemResult` | `CreateEdgesItemResult` |
| `BulkLinkResponse` | `CreateEdgesResponse` |
| `UnlinkResponse` | `DeleteEdgeResponse` |
| `BulkLifecycleRequest` | `UpdateLifecyclesRequest` |
| `BulkLifecycleItem` | `UpdateLifecyclesItem` |
| `BulkLifecycleItemResult` | `UpdateLifecyclesItemResult` |
| `BulkLifecycleResponse` | `UpdateLifecyclesResponse` |
| `BulkMetadataRequest` | `UpdateMetadataRequest` |
| `BulkMetadataItem` | `UpdateMetadataItem` |
| `BulkMetadataItemResult` | `UpdateMetadataItemResult` |
| `BulkMetadataResponse` | `UpdateMetadataResponse` |
| `ScanRequest` | `ListDirectoryRequest` |
| `ScanResponse` | `ListDirectoryResponse` |
| `ScanResultResponse` | `ListDirectoryFile` |
| `ParsedMetadata` | `FileMetadata` |
| `ReabstractRequest` | `RecomputeAbstractsRequest` |
| `ReabstractOutcome` | `RecomputeAbstractsOutcome` |
| `ReabstractReportEntry` | `RecomputeAbstractsReportEntry` |
| `ReabstractReport` | `RecomputeAbstractsReport` |
| `ReabstractProgressEvent` | `RecomputeAbstractsProgressEvent` |
| `ReabstractAlreadyInFlightError` | `RecomputeSkippedVaultAbstractsAlreadyInFlightError` |
| `ReabstractAlreadyInFlightErrorDetail` | `RecomputeSkippedVaultAbstractsAlreadyInFlightErrorDetail` |
| `ReabstractDocumentAlreadyInFlightError` | `RecomputeAbstractAlreadyInFlightError` |
| `ReabstractDocumentAlreadyInFlightErrorDetail` | `RecomputeAbstractAlreadyInFlightErrorDetail` |
| `ReabstractRequiresRecomputeError` | `RecomputeAbstractRequiresPipelineError` |
| `ReabstractRequiresRecomputeErrorDetail` | `RecomputeAbstractRequiresPipelineErrorDetail` |

The `Batch*` ingest schemas, `SummaryEvent` and `ReabstractSummaryEvent` are replaced by the shapes in [ingest_documents.schema.yaml](ingest_documents.schema.yaml). Removed as unused: `LinkRequest`, `LinkResponse`, `SetLifecycleRequest`, `SetLifecycleResponse`, `UpdateMetadataRequest`, `UpdateMetadataResponse`. The names `UpdateMetadataRequest` and `UpdateMetadataResponse` are then reused for the multi-record shapes.
