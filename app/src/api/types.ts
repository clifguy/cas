// Generated from docs/fs by scripts/generate_app_types.py; do not edit.
// Types the client defines for itself are in appTypes.ts.

export type BatchIngestEvent = BatchProgressEvent | BatchSummaryEvent;

export type ReabstractEvent = ReabstractProgressEvent | ReabstractSummaryEvent;

export type IngestEvent = IngestProgressEvent | IngestSummaryEvent;

export interface PendingMetadataQuery {
  limit?: number;
  offset?: number;
  response_mode?: ResponseMode | null;
}

export interface DefaultVaultConfigQuery {
  vault_id: string;
}

export type ErrorCode =
  | 'adapter_config_invalid'
  | 'adapter_not_found'
  | 'ambiguous_document_identifier'
  | 'ambiguous_ingest_source'
  | 'assertions_file_invalid'
  | 'assertions_file_not_found'
  | 'assertions_not_configured'
  | 'auth_failed'
  | 'auth_not_configured'
  | 'auth_required'
  | 'batch_upload_too_large'
  | 'binary_content_refused'
  | 'caller_filesystem_unavailable'
  | 'content_delivery_conflict'
  | 'content_file_missing'
  | 'content_too_large'
  | 'delivery_conflict'
  | 'destructive_config_change'
  | 'document_not_found'
  | 'document_scope_unmatched'
  | 'download_url_unavailable'
  | 'duplicate_content'
  | 'edge_anchor_policy_violation'
  | 'edge_not_found'
  | 'edge_type_in_use'
  | 'edge_type_policy_change_refused'
  | 'empty_file_list'
  | 'expected_head_version_requires_predecessor'
  | 'force_reingest_path_mismatch'
  | 'force_reingest_pin_mismatch'
  | 'force_reingest_retained_copy'
  | 'force_reingest_source_type_mismatch'
  | 'heading_not_found'
  | 'http_error'
  | 'identical_content_supersede'
  | 'identity_provider_unavailable'
  | 'internal_error'
  | 'invalid_action'
  | 'invalid_batch_metadata'
  | 'invalid_directory'
  | 'invalid_doc_type'
  | 'invalid_document_date'
  | 'invalid_document_id'
  | 'invalid_edge_id'
  | 'invalid_filter_shape'
  | 'invalid_filter_value'
  | 'invalid_lifecycle_transition'
  | 'invalid_mode'
  | 'invalid_parameter'
  | 'invalid_sha256'
  | 'invalid_state'
  | 'invalid_vault_id'
  | 'legacy_form'
  | 'lifecycle_state_not_applicable'
  | 'local_open_only'
  | 'local_profile_only'
  | 'merged_from_validation'
  | 'method_not_allowed'
  | 'misplaced_filters'
  | 'misplaced_metadata'
  | 'misplaced_top_level_field'
  | 'missing_document_id'
  | 'missing_document_identifier'
  | 'missing_heading_path'
  | 'missing_ingest_source'
  | 'missing_query'
  | 'missing_relocated_to'
  | 'missing_successor_id'
  | 'mode_parameter_mismatch'
  | 'no_projection'
  | 'open_extension_not_allowed'
  | 'output_path_invalid'
  | 'patch_empty'
  | 'path_traversal_denied'
  | 'pipeline_incomplete'
  | 'pipeline_work_in_flight'
  | 'processing_allowance_unavailable'
  | 'rate_limited'
  | 'reabstract_already_in_flight'
  | 'reabstract_document_already_in_flight'
  | 'reabstract_requires_recompute'
  | 'recompute_pipeline_already_in_flight'
  | 'relocated_from_provenance_mismatch'
  | 'relocated_to_provenance_mismatch'
  | 'relocation_source_undelivered'
  | 'request_body_timeout'
  | 'reserved_transition'
  | 'restore_provenance_mismatch'
  | 'restore_source_not_absolute'
  | 'restore_target_unresolved'
  | 'retired_edge_type'
  | 'retract_target_not_edge'
  | 'route_not_found'
  | 'sage_upstream_timeout'
  | 'sage_upstream_unavailable'
  | 'self_referential_edge'
  | 'semantic_query_too_long'
  | 'source_digest_mismatch'
  | 'source_file_not_found'
  | 'source_path_shared'
  | 'source_type_unresolved'
  | 'source_unreadable'
  | 'staging_edge_not_found'
  | 'stale_chain_head'
  | 'stale_read'
  | 'stale_vault_config'
  | 'statement_timeout'
  | 'storage_query_failed'
  | 'supersede_target_not_active'
  | 'supersedes_edge_exists'
  | 'supersession_cycle'
  | 'synced_from_inapplicable_edge_type'
  | 'synced_from_version_not_in_source_chain'
  | 'tag_patch_overlap'
  | 'tags_add_conflict'
  | 'tags_remove_conflict'
  | 'tbd_policy_edge'
  | 'tier3_doc_type_change_stale_keys'
  | 'tier3_patch_overlap'
  | 'tier3_schema_violation'
  | 'tier3_unique_activation_blocked'
  | 'tier3_unique_constraint_inactive'
  | 'tier3_unique_constraint_violation'
  | 'tier3_unset_conflict'
  | 'transfer_content_too_large'
  | 'transfer_endpoint_not_configured'
  | 'transfer_not_staged'
  | 'transfer_refusal_limit_reached'
  | 'transfer_token_already_used'
  | 'transfer_token_invalid'
  | 'undeclared_edge_type'
  | 'undeclared_key'
  | 'unexpected_relocated_to'
  | 'unexpected_successor_id'
  | 'unknown_filter_key'
  | 'unknown_parameter'
  | 'vault_already_exists'
  | 'vault_config_validation_error'
  | 'vault_migration_in_flight'
  | 'vault_not_found'
  | 'vault_schema_busy'
  | 'vault_source_path_refused'
  | 'vault_source_store_refused'
  | 'vault_source_store_unavailable'
  | 'vault_unavailable'
  | 'write_path_exists'
  | 'write_path_invalid';

export interface VaultListResponse {
  vaults: VaultSummary[];
  count: number;
  unavailable_vaults?: UnavailableVault[];
  inventory_complete?: boolean;
  read_meta?: ReadMeta;
}

export interface VaultSummary {
  id: string;
  name: string;
  description?: string | null;
  document_count: number;
  doc_types?: DocTypeEntry[];
  lifecycle_states?: LifecycleState[];
  adapters?: AdapterInfo[];
  projects?: string[];
}

export interface DocTypeEntry {
  value: string;
  label: string;
}

export interface LifecycleState {
  value: string;
  label: string;
  is_terminal: boolean;
}

export interface AdapterInfo {
  source_type: SourceType;
  extensions: string[];
}

export interface VaultStats {
  total_documents: number;
  by_lifecycle_status: Record<string, number>;
  by_doc_type: Record<string, number>;
  by_source_type: Record<string, number>;
  total_edges: number;
  by_edge_type: Record<string, number>;
  staging_edge_count: number;
  graph_store_size_bytes: number;
  content_store_size_bytes: number;
  content_store_row_count: number;
  content_store_version_count: number;
  content_store_small_fragment_count: number;
  last_ingestion_at: string | null;
  health: HealthIndicators;
  last_optimize?: LastOptimizeSummary | null;
  migration_started_at?: string | null;
}

export interface CreateVaultRequest {
  config: Record<string, unknown>;
}

export interface UpdateVaultConfigRequest {
  vault?: Record<string, unknown> | null;
  document_types?: Record<string, unknown> | null;
  lifecycle?: Record<string, unknown> | null;
  metadata_extraction?: Record<string, unknown> | null;
  adapter_defaults?: Record<string, unknown> | null;
  edge_inference?: Record<string, unknown> | null;
  abstraction?: Record<string, unknown> | null;
  retrieval_health?: Record<string, unknown> | null;
  timing?: Record<string, unknown> | null;
  edge_type_registry?: {
    entries: {
      edge_type: string;
      description: string;
      resolution_policy: 'none' | 'transitive_source' | 'transitive_target' | 'transitive_both';
      writable?: boolean;
    }[];
  };
  expected_config_version?: string;
  dry_run?: boolean;
}

export interface UpdateConfigResponse {
  status: 'updated' | 'previewed' | string;
  config_version?: string | null;
  vault_id: string;
  warnings: string[];
  dry_run?: boolean;
  preview?: VaultConfigPreview | null;
  tier3_uniqueness_activations?: Tier3UniquenessActivation[];
  tier3_uniqueness_collisions?: Tier3UniquenessCollision[];
}

export interface VaultConfigSections {
  vault: VaultIdentityConfig;
  document_types: DocumentTypesConfig;
  lifecycle: LifecycleConfig;
  metadata_extraction: Record<string, unknown>;
  edge_type_registry?: Record<string, unknown>;
  edge_inference: Record<string, unknown>;
  adapter_defaults?: Partial<Record<'markdown' | 'docx' | 'xlsx' | 'pptx' | 'pdf' | 'email' | 'onenote' | 'teams_chat' | 'structured_data' | 'image' | 'audio' | 'video', {
    discovery_selection?: {
      max_values?: number;
      max_regions?: number;
      max_fields?: number;
      max_characters?: number;
      max_candidates?: number;
      max_tokens?: number;
      max_excerpts?: number;
      max_candidate_characters?: number;
      max_retained_bytes?: number;
      max_association_runs?: number;
      max_keyword_characters?: number | null;
      max_in_flight?: number;
    };
    discovery_facts?: {
      max_source_bytes?: number;
      max_depth?: number;
      max_parse_nodes?: number;
      max_rows?: number;
      max_columns?: number;
    };
    dialect?: 'gfm' | 'pandoc';
    heading_style_map?: Record<string, number>;
    preview_rows?: number;
    max_sheets?: number | null;
    max_slides?: number;
    max_pages?: number;
    max_pixels?: number;
    ocr_timeout_seconds?: number;
    [key: string]: unknown;
  }>>;
  abstraction?: VaultAbstractionConfig;
  retrieval_health?: {
    assertions_file?: string;
  };
  timing?: {
    enabled?: boolean;
    log_path?: string | null;
    emit_threshold_ms?: number;
    warn_threshold_ms?: number;
    summary_interval_seconds?: number;
  };
}

export interface VaultIdentityConfig {
  id: string;
  name: string;
  description?: string | null;
  owner: string;
  storage_root: string;
  brain_root: string;
  visibility: 'personal' | 'team' | 'org' | string;
  timezone?: string;
}

export interface VaultAbstractionConfig {
  enabled?: boolean;
  max_abstract_tokens?: number;
  base_abstract_tokens?: number;
  tokens_per_word?: number;
  max_attempts?: number;
  retry_backoff_base_seconds?: number;
  retry_backoff_max_seconds?: number;
  tokens_per_breadth?: number;
  max_input_tokens?: number;
  max_generation_calls?: number;
  max_total_input_tokens?: number;
  max_total_output_tokens?: number;
  hybrid_description?: boolean;
  withholding_classes?: ('unsupported_identifier' | 'bounded_structure' | 'range_role')[];
}

export interface DocumentTypesConfig {
  doc_types: DocTypeConfig[];
}

export interface DocTypeConfig {
  value: string;
  label: string;
  description?: string;
  source_types?: string[];
  metadata_schema?: Record<string, unknown>;
  unique_keys?: string[];
  split_paragraphs?: boolean;
}

export interface LifecycleConfig {
  states: LifecycleStateConfig[];
  transitions: LifecycleTransitionConfig[];
  base_states_required?: boolean;
}

export interface LifecycleStateConfig {
  value: string;
  label: string;
  description?: string;
  is_terminal?: boolean;
  satisfies_dependency?: boolean | null;
  doc_types?: string[] | null;
}

export interface LifecycleTransitionConfig {
  from_state: string;
  action: string;
  to_state: string;
  semantics?: string;
  creates_edge?: string;
  doc_types?: string[] | null;
}

export interface VaultConfigResponse {
  edge_type_registry?: {
    entries: {
      edge_type: string;
      description: string;
      resolution_policy: 'none' | 'transitive_source' | 'transitive_target' | 'transitive_both';
      writable?: boolean;
    }[];
  };
  config_version?: string;
  [key: string]: unknown;
}

export interface Document {
  processing_coverage?: ProcessingCoverage;
  media_properties?: MediaProperties | null;
  id: string;
  title: string;
  source_type: SourceType;
  source_path: string;
  lifecycle_status: string;
  version_label?: string | null;
  project?: string | null;
  tags?: string[];
  authority_scope?: string | null;
  doc_type?: string | null;
  source_content_hash?: string;
  stored_content_hash?: string | null;
  adapter_version?: string;
  created_by: string;
  created_by_name?: string | null;
  created_at: string;
  last_modified_by: string;
  last_modified_by_name?: string | null;
  created_client?: string | null;
  created_agent?: AssertedAgent | null;
  last_modified_client?: string | null;
  last_modified_agent?: AssertedAgent | null;
  updated_at: string;
  version_token?: string;
  projected_at?: string | null;
  indexed_at?: string | null;
  source_modified_at?: string | null;
  document_date?: string | null;
  semantic_abstract?: string | null;
  pipeline_status: PipelineStatus | string;
  pipeline_error?: string | null;
  tier3_metadata?: Record<string, unknown> | null;
  adapter_config?: Record<string, unknown> | null;
  metadata_confirmed?: boolean;
  relocated_from?: RelocationPointer | null;
  relocated_to?: RelocationPointer | null;
}

export interface OpenDocumentResponse {
  opened: true;
  path: string;
}

export interface DocumentDownloadUrlResponse {
  warnings?: string[] | null;
  processing_coverage?: ProcessingCoverage;
  download_url: string;
}

export interface UpdateMetadataRequest {
  title?: string | null;
  version_label?: string | null;
  project?: string | null;
  tags?: ListFieldPatch | null;
  doc_type?: string | null;
  authority_scope?: string | null;
  document_date?: string | null;
  tier3_metadata?: Tier3Patch | null;
  expected_version?: string | null;
  dry_run?: boolean;
}

export interface ReprocessingRequest {
  reprocessing_decision?: string | null;
}

export interface ReabstractStartedResponse {
  status: 'reabstract_started';
  document_id: string;
  dispatched_at: string;
}

export interface DiscoverRequest {
  query?: string | null;
  mode?: RetrievalMode;
  scope?: RetrievalScope;
  filters?: RetrievalFilters | null;
  document_id?: string | null;
  heading_path?: string | null;
  limit?: number;
  offset?: number;
  use_hybrid?: boolean;
  use_abstract_prefilter?: boolean;
  include_abstracts?: boolean;
  min_relevance?: number | null;
  sort_by?: CatalogSortBy | `tier3:${string}` | null;
  sort_order?: SortOrder | null;
  target?: RetrievalTarget;
  response_mode?: ResponseMode | null;
  facet_fields?: (FacetField | `tier3:${string}`)[] | null;
  facet_value_limit?: number | null;
}

export interface DiscoverResponse {
  mode: RetrievalMode | string;
  target?: RetrievalTarget;
  results: DiscoverHit[];
  total_available?: number;
  hints?: Record<string, unknown> | null;
  read_meta?: ReadMeta;
}

export interface ChainResponse {
  chain: ChainEntry[];
  head_id: string;
  tail_id: string;
  query_position: number;
  length: number;
  total_length: number;
  is_linear: boolean;
  available_edge_types?: string[] | null;
  read_meta?: ReadMeta;
}

export interface TraverseRequest {
  start_id: string;
  edge_type?: string | null;
  direction?: TraversalDirection;
  depth?: number;
  debug?: boolean;
}

export interface TraverseResponse {
  warnings?: string[] | null;
  start_id: string;
  nodes: TraversalNode[];
  resolution_path?: ResolutionPathEntry[] | null;
  truncated?: boolean;
  read_meta?: ReadMeta;
}

export interface EdgeVocabulary {
  read_meta?: ReadMeta;
  entries: EdgeDefinition[];
}

export interface LinkRequest {
  source_id: string;
  target_id?: string | null;
  edge_type: string;
  source_valid_from_version?: string | null;
  target_valid_from_version?: string | null;
  retracted_edge_id?: string | null;
  notes?: string | null;
  rationale?: string | null;
  rationale_kind?: RationaleKind | null;
  synced_from_version?: string | null;
  synced_from_content_hash?: string | null;
  dry_run?: boolean;
}

export interface PendingMetadataPage {
  items: PendingMetadata[];
  total_available: number;
  limit: number;
  offset: number;
  response_mode: ResponseMode;
  warnings?: string[] | null;
  read_meta?: ReadMeta;
}

export interface PendingMetadata {
  document: Document;
  extracted_fields: Record<string, ExtractedField>;
}

export interface StagingEdgeListResponse {
  items: StagingEdge[];
  count: number;
  read_meta?: ReadMeta;
}

export interface StagingEdgeUpdateRequest {
  action: string;
  agent?: string | null;
}

export interface StagingEdgeConfirmResponse {
  confirmed: true;
  staging_edge_id: string;
  production_edge_id: string;
}

export interface StagingEdgeDismissResponse {
  dismissed: true;
  staging_edge_id: string;
}

export interface BulkLifecycleRequest {
  items: BulkLifecycleItem[];
  response_mode?: ResponseMode | null;
  agent?: string | null;
  dry_run?: boolean;
}

export interface BulkLifecycleResponse {
  results: BulkLifecycleItemResult[];
  success_count: number;
  error_count: number;
  total: number;
  dry_run?: boolean;
}

export interface BulkMetadataRequest {
  items: BulkMetadataItem[];
  response_mode?: ResponseMode | null;
  agent?: string | null;
  dry_run?: boolean;
}

export interface BulkMetadataResponse {
  results: BulkMetadataItemResult[];
  success_count: number;
  error_count: number;
  total: number;
  dry_run?: boolean;
}

export interface BulkLinkRequest {
  items: BulkLinkItem[];
  response_mode?: ResponseMode | null;
  agent?: string | null;
  dry_run?: boolean;
}

export interface BulkLinkResponse {
  results: BulkLinkItemResult[];
  success_count: number;
  error_count: number;
  total: number;
  dry_run?: boolean;
}

export interface BatchIngestUploadForm {
  files: string[];
  metadata: string;
}

export interface BatchIngestUploadMetadata {
  infer_edges?: boolean;
  needs_review?: boolean;
  agent?: string | null;
  dry_run?: boolean;
  files: BatchIngestFileMetadata[];
}

export interface BatchProgressEvent {
  event_type: 'progress';
  file_index: number;
  total_files: number;
  filename: string;
  stage: 'projection';
  status: 'started' | 'completed' | 'failed';
  document_id?: string | null;
  error?: string | null;
}

export interface BatchSummaryEvent {
  event_type: 'summary';
  documents_created: BatchDocumentsCreated;
  metadata_pending: number;
  edges_created: Record<string, number>;
  edges_staged: Record<string, number>;
  edges_removed: number;
  edges_dropped: number;
  abstracts_generated: number;
  abstracts_deferred: number;
  error_count: number;
  errors: BatchIngestFileError[];
  pipeline_failures?: BatchPipelineFailure[];
  edge_warnings?: EdgeWarning[] | null;
  dry_run?: boolean;
  previews?: IngestPreview[] | null;
}

export interface BatchDocumentsCreated {
  new: number;
  new_version: number;
}

export interface ReabstractRequest {
  include_pdf?: boolean;
}

export interface ReabstractReport {
  vault_id: string;
  reabstracted_count: number;
  skipped_pdf_count: number;
  no_readable_text_count?: number;
  failed_count: number;
  entries: ReabstractReportEntry[];
}

export interface ReabstractProgressEvent {
  event_type: 'progress';
  processed: number;
  total: number;
  current_document_id: string;
  current_title: string;
  status: 'started' | 'completed' | 'failed' | 'skipped';
  outcome?: ReabstractOutcome | null;
  error?: string | null;
  elapsed_seconds?: number | null;
}

export interface ReabstractSummaryEvent {
  event_type: 'summary';
  vault_id: string;
  reabstracted_count: number;
  skipped_pdf_count: number;
  no_readable_text_count?: number;
  failed_count: number;
  entries: ReabstractReportEntry[];
}

export interface OptimizeContentStoreReport {
  vault_id: string;
  cleanup_older_than_days: number;
  started_at: string;
  finished_at: string;
  pre_bytes: number;
  post_bytes: number;
  bytes_reclaimed: number;
  pre_versions: number;
  post_versions: number;
  pre_fragments: number;
  post_fragments: number;
  pre_small_fragments: number;
  post_small_fragments: number;
}

export interface ScanRequest {
  vault_id: string;
  directory: string;
  max_depth?: number | null;
}

export interface ScanResponse {
  files: ScanResultItem[];
  warnings: string[];
  truncated?: boolean;
}

export interface ScanResultItem {
  file_path: string;
  file_hash: string;
  source_modified_at: string;
  source_type?: string | null;
  parsed_metadata: ParsedMetadataItem;
  sage_status: 'new' | 'modified' | 'unchanged' | 'no_adapter';
}

export interface ParsedMetadataItem {
  title: string;
  date?: string | null;
  project?: string | null;
  codes?: string[];
  version?: string | null;
  doc_type?: string | null;
  tags?: string[];
}

export interface IngestFileItem {
  file_path: string;
  source_type: string;
  sha256?: string | null;
  parsed_metadata?: ParsedMetadataItem | null;
  tier3_metadata?: Record<string, unknown> | null;
}

export interface AppIngestRequest {
  vault_id: string;
  files: IngestFileItem[];
  infer_edges?: boolean;
  needs_review?: boolean;
  dry_run?: boolean;
  agent?: string | null;
}

export interface IngestProgressEvent {
  event_type: 'progress';
  file_index: number;
  total_files: number;
  filename: string;
  stage: 'projection';
  status: 'started' | 'completed' | 'failed';
  document_id?: string | null;
  error?: string | null;
}

export interface IngestSummaryEvent {
  event_type: 'summary';
  documents_created: {
    new: number;
    new_version: number;
  };
  metadata_pending: number;
  edges_created: Record<string, number>;
  edges_staged: Record<string, number>;
  edges_removed: number;
  edges_dropped: number;
  abstracts_generated: number;
  abstracts_deferred: number;
  error_count: number;
  errors: BatchIngestFileError[];
  pipeline_failures?: BatchPipelineFailure[];
  edge_warnings?: EdgeWarning[] | null;
  dry_run?: boolean;
  previews?: AppIngestPreview[] | null;
}

export interface AppIngestPreview {
  dry_run: true;
  would_create: boolean;
  resolved_doc_type: string;
  resolved_source_type: string;
  source_content_hash: string | null;
  duplicate_of: string | null;
  predecessor_id: string | null;
  would_supersede: boolean;
  tier3_validated: boolean;
  requirements: DocTypeRequirements;
}

export interface UserClaims {
  subject: string;
  name?: string | null;
  email?: string | null;
}

export interface SessionInfo {
  authenticated: boolean;
  user?: UserClaims | null;
}

export interface LoginChallenge {
  authorization_url: string;
  state: string;
}

export interface ErrorResponse {
  code: string;
  message: string;
  detail?: Record<string, unknown> | null;
  read_meta?: ReadMeta;
}

export interface AppErrorResponse {
  code: string;
  message: string;
  detail?: Record<string, unknown> | null;
  read_meta?: ReadMeta;
}

export interface BatchUploadTooLargeErrorDetail {
  max_bytes: number;
}

export interface InvalidParameterErrorDetail {
  parameter: string;
  value: unknown;
  constraint: string;
  hint?: string;
}

export type ResponseMode = 'light' | 'full';

export interface UnavailableVault {
  id: string;
  reason: 'configuration_missing' | 'configuration_invalid' | 'storage_outdated' | 'load_failed' | 'storage_absent' | 'storage_error';
}

export interface ReadMeta {
  success: boolean;
  body_present: boolean;
  body_length?: number | null;
  projection_status?: 'current' | 'stale' | null;
  projection_recovery?: string | null;
  server_build: string;
  vault_config_fingerprint?: string | null;
}

export type SourceType = 'markdown' | 'docx' | 'xlsx' | 'pptx' | 'pdf' | 'email' | 'onenote' | 'teams_chat' | 'structured_data' | 'image' | 'audio' | 'video';

export interface HealthIndicators {
  pending_metadata_count: number;
  pending_edge_count: number;
  deferred_abstract_count: number | null;
  failed_ingestion_count: number;
  interrupted_abstract_count: number;
}

export interface LastOptimizeSummary {
  at: string;
  bytes_reclaimed: number;
  versions_cleaned: number;
  fragments_merged: number;
}

export interface VaultConfigPreview {
  changed_sections: string[];
}

export interface Tier3UniquenessActivation {
  doc_type: string;
  field: string;
}

export interface Tier3UniquenessCollision {
  doc_type: string;
  field: string;
  value: unknown;
  document_ids: string[];
}

export interface ProcessingCoverage {
  source_retention?: CoverageDimension;
  inspection?: CoverageDimension;
  projection?: CoverageDimension;
  keyword_indexing?: CoverageDimension;
  passage_embeddings?: CoverageDimension;
  abstraction_evidence?: CoverageDimension;
  abstraction_quality?: AbstractionQuality;
  served_abstraction_generation?: number | null;
  configurations?: Record<string, Record<string, unknown>> | null;
  attempt?: number;
}

export interface MediaProperties {
  media_type: string;
  width?: number | null;
  height?: number | null;
  duration_seconds?: number | null;
  bitrate_bps?: number | null;
  tracks?: MediaTrack[];
  capture_time?: string | null;
  capture_location?: MediaCaptureLocation | null;
  capture_device?: string | null;
}

export interface AssertedAgent {
  name: string;
  trust?: 'asserted';
  source: 'header' | 'parameter';
}

export type PipelineStatus = 'projection_complete' | 'indexing_in_progress' | 'indexing_complete' | 'abstraction_in_progress' | 'abstraction_complete' | 'abstraction_skipped' | 'abstraction_interrupted' | 'failed';

export interface RelocationPointer {
  vault_id: string;
  document_id: string;
  server_address?: string | null;
  source_content_hash: string;
  relocated_at: string;
}

export interface ListFieldPatch {
  add?: string[] | null;
  remove?: string[] | null;
}

export interface Tier3Patch {
  set?: Record<string, unknown> | null;
  unset?: string[] | null;
}

export type RetrievalMode = 'semantic' | 'keyword' | 'catalog' | 'deterministic';

export type RetrievalScope = 'all' | 'authoritative' | 'specific' | 'filtered';

export interface RetrievalFilters {
  doc_type?: string | null;
  project?: string | null;
  lifecycle_status?: string | null;
  exclude_terminal_lifecycle?: boolean | null;
  tags?: string[] | null;
  document_ids?: string[] | null;
  pipeline_status?: string | null;
  source_type?: SourceType | null;
  tier3_metadata?: Record<string, unknown> | null;
  provenance?: ProvenanceFilter | null;
  source_id?: string | null;
  target_id?: string | null;
  edge_type?: string | null;
}

export type CatalogSortBy = 'title' | 'doc_type' | 'document_date' | 'lifecycle_status';

export type SortOrder = 'asc' | 'desc';

export type RetrievalTarget = 'documents' | 'edges' | 'facets';

export type FacetField = 'doc_type' | 'lifecycle_status' | 'source_type' | 'pipeline_status' | 'tags' | 'created_by' | 'last_modified_by' | 'created_client' | 'last_modified_client' | 'created_agent' | 'last_modified_agent';

export interface DiscoverHit {
  document: DocumentSummary;
  chunk_content?: string | null;
  heading_path?: string | null;
  relevance_score?: number | null;
  matched_chunk_count?: number | null;
  available_passage_count?: number | null;
  keyword_indexed_passage_count?: number | null;
  embedded_passage_count?: number | null;
  matched_passage_count?: number | null;
}

export interface ChainEntry {
  id: string;
  title: string;
  version_label?: string | null;
  lifecycle_status: string;
  document_date?: string | null;
  position: number;
}

export type TraversalDirection = 'outbound' | 'inbound' | 'both';

export interface TraversalNode {
  document: DocumentSummary;
  edge: Edge;
  depth: number;
  edge_counts: Record<string, number>;
}

export interface ResolutionPathEntry {
  event_type: 'anchor_hit' | 'anchor_miss' | 'retracts_applied' | 'tombstone_applied';
  edge_id: string;
  anchor_field?: 'source_valid_from_version' | 'target_valid_from_version' | null;
  anchor_version?: string | null;
  retracted_edge_id?: string | null;
  tombstone_version?: string | null;
}

export interface EdgeDefinition {
  edge_type: string;
  description: string;
  origin: 'standard' | 'auxiliary' | 'reserved';
  resolution_policy: ResolutionPolicy;
  writable: boolean;
}

export type RationaleKind = 'version_chain' | 'references_mention' | 'filename_code_match' | 'manual';

export interface ExtractedField {
  value?: string | null;
  source: 'filename' | 'content' | 'default';
  alt_value?: string | null;
  alt_source?: string | null;
}

export interface StagingEdge {
  id: string;
  source_id: string;
  target_id: string;
  edge_type: string;
  inference_evidence: string;
  confidence_tier?: number;
  created_at: string;
}

export interface BulkLifecycleItem {
  document_id?: string | null;
  action: string;
  successor_id?: string | null;
  relocated_to?: RelocationPointer | null;
}

export interface BulkLifecycleItemResult {
  document_id?: string | null;
  status: 'success' | 'error';
  document?: Document | null;
  warnings?: string[] | null;
  error?: Record<string, unknown> | null;
  changes?: FieldChange[] | null;
  created_edge?: Edge | null;
}

export interface BulkMetadataItem {
  document_id?: string | null;
  title?: string | null;
  version_label?: string | null;
  project?: string | null;
  tags?: ListFieldPatch | null;
  doc_type?: string | null;
  authority_scope?: string | null;
  document_date?: string | null;
  tier3_metadata?: Tier3Patch | null;
  expected_version?: string | null;
}

export interface BulkMetadataItemResult {
  document_id?: string | null;
  status: 'success' | 'error';
  document?: Document | null;
  warnings?: string[] | null;
  error?: Record<string, unknown> | null;
  changes?: FieldChange[] | null;
}

export interface BulkLinkItem {
  source_id: string;
  target_id?: string | null;
  edge_type: string;
  source_valid_from_version?: string | null;
  target_valid_from_version?: string | null;
  retracted_edge_id?: string | null;
  notes?: string | null;
  rationale?: string | null;
  rationale_kind?: RationaleKind | null;
  synced_from_version?: string | null;
  synced_from_content_hash?: string | null;
}

export interface BulkLinkItemResult {
  source_id: string;
  target_id?: string | null;
  edge_type: string;
  status: 'success' | 'error';
  edge?: Edge | null;
  created?: boolean | null;
  existing_rationale?: string | null;
  error?: Record<string, unknown> | null;
}

export interface BatchIngestFileMetadata {
  source_type?: string | null;
  sha256?: string | null;
  parsed_metadata?: BatchIngestParsedMetadata | null;
  tier3_metadata?: Record<string, unknown> | null;
}

export interface BatchIngestFileError {
  file_index: number;
  filename: string;
  source_path: string;
  message: string;
  code?: string | null;
  detail?: Record<string, unknown> | null;
}

export interface BatchPipelineFailure {
  file_index: number;
  filename: string;
  document_id: string;
  pipeline_error?: string | null;
}

export interface EdgeWarning {
  source: string;
  target: string;
  edge_type: string;
  reason: string;
  detail: string;
}

export interface IngestPreview {
  dry_run: true;
  would_create: boolean;
  resolved_doc_type: string;
  resolved_source_type: SourceType;
  source_content_hash: string | null;
  duplicate_of: string | null;
  predecessor_id: string | null;
  would_supersede: boolean;
  tier3_validated: boolean;
  requirements: DocTypeRequirements;
}

export interface ReabstractReportEntry {
  document_id: string;
  outcome: ReabstractOutcome;
  error_message?: string | null;
  elapsed_seconds?: number | null;
}

export type ReabstractOutcome = 'success' | 'skipped_pdf' | 'llm_failure' | 'still_skipped' | 'timeout' | 'interrupted' | 'dispatch_failed' | 'no_readable_text';

export interface DocTypeRequirements {
  doc_type: string;
  is_declared: boolean;
  has_metadata_schema: boolean;
  declared_tier3_fields: string[];
  required_tier3_fields: string[];
  unique_tier3_fields: string[];
  active_unique_tier3_fields?: string[] | null;
  permitted_source_types: string[] | null;
}

export interface CoverageDimension {
  scope: 'unknown' | 'pending' | 'not_applicable' | 'limited' | 'complete';
  generation?: number | null;
  identity?: ProcessingIdentity | null;
  configuration_ref?: string | null;
  counts?: CoverageCount[];
  limitations?: string[];
  ranges?: CoverageRange[];
  unknown_remainder?: boolean;
  manifest?: CoverageManifest | null;
  selection_summary?: SelectionSummary | null;
}

export interface AbstractionQuality {
  mode?: 'unknown' | 'recording_generated' | 'screened_generated' | 'extractive_fallback' | 'unavailable';
  policy?: string | null;
  generation?: number | null;
  identity?: ProcessingIdentity | null;
  configuration_ref?: string | null;
  checks?: string[];
  findings?: string[];
  calibration_refs?: Record<string, string>;
  measurements?: string[];
  measurements_limited?: boolean;
  candidate_sha256?: string | null;
}

export interface MediaTrack {
  kind: 'audio' | 'video';
  codec: string;
  sample_rate_hz?: number | null;
  channels?: number | null;
  bit_depth?: number | null;
  frame_rate?: number | null;
}

export interface MediaCaptureLocation {
  latitude: number;
  longitude: number;
  altitude?: number | null;
}

export interface ProvenanceFilter {
  created_by?: string | null;
  created_client?: string | null;
  created_agent?: string | null;
  last_modified_by?: string | null;
  last_modified_client?: string | null;
  last_modified_agent?: string | null;
}

export interface DocumentSummary {
  processing_coverage?: ProcessingCoverage;
  media_properties?: MediaProperties | null;
  id: string;
  title: string;
  lifecycle_status: string;
  version_token?: string;
  source_type: SourceType;
  version_label?: string | null;
  project?: string | null;
  doc_type?: string | null;
  tags?: string[];
  semantic_abstract?: string | null;
  tier3_metadata?: Record<string, unknown> | null;
  source_path?: string | null;
  source_modified_at?: string | null;
  document_date?: string | null;
  relocated_from?: RelocationPointer | null;
  relocated_to?: RelocationPointer | null;
}

export interface Edge {
  id: string;
  source_id: string;
  target_id?: string | null;
  edge_type: string;
  resolution_policy?: ResolutionPolicy | null;
  source_valid_from_version?: string | null;
  target_valid_from_version?: string | null;
  valid_until_version?: string | null;
  retracted_edge_id?: string | null;
  created_at: string;
  created_by?: string | null;
  created_by_name?: string | null;
  created_client?: string | null;
  created_agent?: AssertedAgent | null;
  notes?: string | null;
  rationale?: string | null;
  rationale_kind?: RationaleKind;
  synced_from_version?: string | null;
  synced_from_content_hash?: string | null;
}

export type ResolutionPolicy = 'none' | 'transitive_source' | 'transitive_target' | 'transitive_both' | 'TBD';

export interface FieldChange {
  path: string;
  before?: unknown;
  after?: unknown;
}

export interface BatchIngestParsedMetadata {
  title?: string | null;
  date?: string | null;
  project?: string | null;
  codes?: string[] | null;
  version?: string | null;
  doc_type?: string | null;
  tags?: string[] | null;
}

export interface ProcessingIdentity {
  source_hash: string;
  adapter: string;
  policy: string;
  tokenization: string;
}

export interface CoverageCount {
  unit: 'bytes' | 'characters' | 'records' | 'passages' | 'tokens' | 'regions' | 'fields' | 'occurrences';
  observed: number;
  represented: number;
  total: number | null;
}

export interface CoverageRange {
  location: string;
  start: number;
  end: number;
}

export interface CoverageManifest {
  generation: number;
  source_hash: string;
  content_hash: string;
  entries: CoverageRange[];
  unknown_remainder: boolean;
}

export interface SelectionSummary {
  outcome: 'complete' | 'limited' | 'interrupted';
  selected_inputs: number;
  selected_tokens: number;
  established_occurrences: number;
  associations_complete: boolean;
  boundary?: string | null;
}
