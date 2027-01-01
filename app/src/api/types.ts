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
  /** Measured under the enclosing dimension's identity.tokenization rule. */
  selected_tokens: number;
  /** A lower bound when associations_complete is false. */
  established_occurrences: number;
  associations_complete: boolean;
  boundary?: string | null;
}

export interface CoverageDimension {
  scope: 'unknown' | 'pending' | 'not_applicable' | 'limited' | 'complete';
  generation?: number | null;
  identity?: ProcessingIdentity | null;
  configuration_ref?: string | null;
  limitations?: string[];
  counts?: CoverageCount[];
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

export interface MediaCaptureLocation {
  latitude: number;
  longitude: number;
  altitude?: number | null;
}

export interface MediaTrack {
  kind: "audio" | "video";
  codec: string;
  sample_rate_hz?: number | null;
  channels?: number | null;
  bit_depth?: number | null;
  frame_rate?: number | null;
}

/** System-populated intrinsic properties of a media recording; null otherwise. */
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

export interface ProcessingCoverage {
  /** Omitted means unknown historical quality, never screened. */
  abstraction_quality?: AbstractionQuality;
  served_abstraction_generation?: number | null;
  configurations?: Record<string, Record<string, unknown>> | null;
  attempt: number;
  source_retention: CoverageDimension;
  inspection: CoverageDimension;
  projection: CoverageDimension;
  keyword_indexing: CoverageDimension;
  passage_embeddings: CoverageDimension;
  abstraction_evidence: CoverageDimension;
}

// TypeScript interfaces matching SAGE Core API and application backend response shapes.

// --- Vault ---

export interface VaultSummary {
  id: string;
  name: string;
  description?: string | null;
  document_count: number;
  doc_types: DocTypeEntry[];
  lifecycle_states: LifecycleState[];
  adapters: AdapterInfo[];
  projects: string[];
}

export type VaultUnavailableReason =
  | 'configuration_missing'
  | 'configuration_invalid'
  | 'storage_outdated'
  | 'load_failed'
  | 'storage_absent'
  | 'storage_error';

export interface UnavailableVault {
  id: string;
  reason: VaultUnavailableReason;
}

export interface VaultListResponse {
  vaults: VaultSummary[];
  count: number;
  unavailable_vaults: UnavailableVault[];
  // False when the server could not read its vault inventory at startup.
  inventory_complete: boolean;
  // Names the build that answered; no configuration fingerprint, since the
  // list spans every vault.
  read_meta?: ReadMeta;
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
  source_type: string;
  extensions: string[];
}

// --- Vault Stats ---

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

// --- Document ---

/**
 * Where a document's counterpart lives after it relocated between vaults.
 * Recorded on both sides of the move and never followed: the vault id and
 * server address are hints, and the content hash is what confirms a
 * resolution reached the intended document.
 */
export interface RelocationPointer {
  vault_id: string;
  document_id: string;
  server_address: string | null;
  source_content_hash: string;
  relocated_at: string;
}

// An agent a write was attributed to, as the caller asserted it; never
// verified (CAS-ADR-056).
export interface AssertedAgent {
  name: string;
  trust?: 'asserted';
  source: 'header' | 'parameter';
}

// Write-provenance filter: every key given must match exactly, and an agent
// key matches the agent's name.
export interface ProvenanceFilter {
  created_by?: string | null;
  created_client?: string | null;
  created_agent?: string | null;
  last_modified_by?: string | null;
  last_modified_client?: string | null;
  last_modified_agent?: string | null;
}

export interface Document {
  processing_coverage?: ProcessingCoverage;
  media_properties?: MediaProperties | null;
  id: string;
  title: string;
  source_type: string;
  source_path: string;
  lifecycle_status: string;
  version_label?: string | null;
  project?: string | null;
  tags: string[];
  authority_scope?: string | null;
  doc_type?: string | null;
  source_content_hash: string;
  stored_content_hash?: string | null;
  adapter_version: string;
  // The principal's stable key; the display name beside it is a snapshot
  // taken at write time, never a key (CAS-ADR-056).
  created_by: string;
  created_by_name?: string | null;
  created_at: string;
  last_modified_by: string;
  last_modified_by_name?: string | null;
  // The client is server-derived from the validated token; the agent is
  // caller-asserted and never verified (CAS-ADR-056).
  created_client?: string | null;
  created_agent?: AssertedAgent | null;
  last_modified_client?: string | null;
  last_modified_agent?: AssertedAgent | null;
  updated_at: string;
  // The optimistic-concurrency token; pipeline work does not advance it.
  version_token?: string;
  projected_at?: string | null;
  indexed_at?: string | null;
  source_modified_at?: string | null;
  document_date?: string | null;
  semantic_abstract?: string | null;
  pipeline_status: string;
  pipeline_error?: string | null;
  tier3_metadata?: Record<string, unknown> | null;
  adapter_config?: Record<string, unknown> | null;
  metadata_confirmed?: boolean;
  relocated_from?: RelocationPointer | null;
  relocated_to?: RelocationPointer | null;
}

export interface DocumentSummary {
  processing_coverage?: ProcessingCoverage;
  media_properties?: MediaProperties | null;
  id: string;
  title: string;
  lifecycle_status: string;
  // Opaque: compare for equality to detect a changed document.
  version_token?: string;
  source_type: string;
  source_path?: string | null;
  version_label?: string | null;
  project?: string | null;
  doc_type?: string | null;
  tags: string[];
  document_date?: string | null;
  source_modified_at?: string | null;
  semantic_abstract?: string | null;
  tier3_metadata?: Record<string, unknown> | null;
  relocated_from?: RelocationPointer | null;
  relocated_to?: RelocationPointer | null;
}

// --- Edge ---

// Resolution policy controlling chain-scoped edge resolution (CAS-ADR-017).
export type ResolutionPolicy =
  | 'none'
  | 'transitive_source'
  | 'transitive_target'
  | 'transitive_both'
  | 'TBD';

// Provenance source of an edge's rationale text.
export type RationaleKind =
  | 'version_chain'
  | 'references_mention'
  | 'filename_code_match'
  | 'manual';

export interface Edge {
  id: string;
  source_id: string;
  // Null on `retracts` edges, which target an edge instance via
  // retracted_edge_id rather than a document.
  target_id?: string | null;
  edge_type: string;
  resolution_policy?: ResolutionPolicy;
  // Anchor fields governed by resolution_policy (CAS-ADR-017).
  source_valid_from_version?: string | null;
  target_valid_from_version?: string | null;
  // Set atomically by a merged_from termination on predecessor edges.
  // Resolution suppresses tombstoned edges downstream of this version.
  valid_until_version?: string | null;
  // Set only on `retracts` edges; identifies the retracted edge instance.
  retracted_edge_id?: string | null;
  created_at: string;
  // Who created the edge, through which client, and the asserted agent.
  created_by?: string | null;
  created_by_name?: string | null;
  created_client?: string | null;
  created_agent?: AssertedAgent | null;
  notes?: string | null;
  rationale?: string | null;
  rationale_kind?: RationaleKind;
  // The source-chain version and content hash this edge's content was
  // copied or derived from when it was asserted.
  synced_from_version?: string | null;
  synced_from_content_hash?: string | null;
}

export interface StagingEdge {
  id: string;
  source_id: string;
  target_id: string;
  edge_type: string;
  inference_evidence: string;
  confidence_tier: number;
  created_at: string;
}

export interface StagingEdgeListResponse {
  items: StagingEdge[];
  count: number;
  read_meta?: ReadMeta;
}

// --- Search / Discover ---

export interface DiscoverHit {
  document: DocumentSummary;
  chunk_content?: string | null;
  heading_path?: string | null;
  relevance_score?: number | null;
  // Sections of the document that matched, in the scored modes.
  matched_chunk_count?: number | null;
  available_passage_count?: number | null;
  keyword_indexed_passage_count?: number | null;
  embedded_passage_count?: number | null;
  matched_passage_count?: number | null;
}

// Filters narrowing a discover request.
export interface RetrievalFilters {
  doc_type?: string;
  lifecycle_status?: string;
  // Narrows to the population the doc-scoped health indicators count:
  // the server resolves which states are terminal from the vault's own
  // lifecycle config, so nothing here enumerates them.
  exclude_terminal_lifecycle?: boolean;
  pipeline_status?: string;
  tags?: string[];
  project?: string;
  document_ids?: string[];
  source_type?: string;
  tier3_metadata?: Record<string, unknown>;
  provenance?: ProvenanceFilter | null;
  source_id?: string;
  target_id?: string;
  edge_type?: string;
}

// Self-describing markers on a read response (CAS-ADR-039).
export interface ReadMeta {
  success: boolean;
  body_present: boolean;
  body_length?: number | null;
  projection_status?: 'current' | 'stale' | null;
  projection_recovery?: string | null;
  server_build: string;
  vault_config_fingerprint?: string | null;
}

export interface DiscoverRequest {
  mode: 'semantic' | 'keyword' | 'deterministic' | 'catalog';
  query?: string;
  // Deterministic mode addresses one section of one document.
  document_id?: string;
  heading_path?: string;
  scope?: string;
  target?: 'documents' | 'edges' | 'facets';
  facet_fields?:
    | (
        | 'doc_type'
        | 'lifecycle_status'
        | 'source_type'
        | 'pipeline_status'
        | 'tags'
        | 'created_by'
        | 'last_modified_by'
        | 'created_client'
        | 'last_modified_client'
        | 'created_agent'
        | 'last_modified_agent'
        | `tier3:${string}`
      )[]
    | null;
  facet_value_limit?: number | null;
  filters?: RetrievalFilters;
  limit?: number;
  offset?: number;
  use_hybrid?: boolean;
  use_abstract_prefilter?: boolean;
  include_abstracts?: boolean;
  min_relevance?: number | null;
  sort_by?: 'title' | 'doc_type' | 'document_date' | 'lifecycle_status' | `tier3:${string}`;
  sort_order?: 'asc' | 'desc';
  // Payload depth. Left unset, a catalog page large enough to overrun the
  // server's inline-response budget comes back in the stripped shape, which
  // drops source_path and document_date -- two columns the catalog table
  // renders. Requests that read those fields say 'full' and mean it.
  response_mode?: 'light' | 'full';
}

export interface DiscoverResponse {
  mode: string;
  target?: 'documents' | 'edges' | 'facets';
  results: DiscoverHit[];
  total_available: number;
  hints?: Record<string, unknown> | null;
  read_meta?: ReadMeta;
}

// --- Graph ---

export interface TraversalNode {
  document: DocumentSummary;
  edge: Edge;
  depth: number;
  edge_counts: Record<string, number>;
}

export interface ChainEntry {
  id: string;
  title: string;
  version_label?: string | null;
  lifecycle_status: string;
  document_date?: string | null;
  position: number;
}

export interface ChainResponse {
  chain: ChainEntry[];
  head_id: string;
  tail_id: string;
  query_position: number;
  length: number;
  total_length: number;
  is_linear: boolean;
  // Other edge types on the queried document, when the requested one
  // produced no chain.
  available_edge_types?: string[] | null;
  read_meta?: ReadMeta;
}

export interface TraverseRequest {
  start_id: string;
  edge_type?: string;
  direction?: 'outbound' | 'inbound' | 'both';
  depth?: number;
  // Opt-in chain-scoped resolution trace (CAS-ADR-017).
  debug?: boolean;
}

export interface TraverseResponse {
  start_id: string;
  nodes: TraversalNode[];
  // Populated only when the request set `debug: true`.
  resolution_path?: ResolutionPathEntry[] | null;
  // True when the walk hit the server's row limit and stopped early.
  truncated?: boolean;
  warnings?: string[] | null;
  read_meta?: ReadMeta;
}

// One decision event from the chain-scoped edge resolver (CAS-ADR-017).
export interface ResolutionPathEntry {
  event_type: 'anchor_hit' | 'anchor_miss' | 'retracts_applied' | 'tombstone_applied';
  edge_id: string;
  anchor_field?: 'source_valid_from_version' | 'target_valid_from_version' | null;
  anchor_version?: string | null;
  retracted_edge_id?: string | null;
  tombstone_version?: string | null;
}

// A single edge assertion is a bulk item plus `dry_run`, which a bulk batch
// carries once on its envelope and refuses per item (CAS-ADR-029).
export interface LinkRequest extends BulkLinkItem {
  dry_run?: boolean;
}

// --- Review ---

// One field's extracted value and where it came from.
export interface ExtractedField {
  value?: string | null;
  source: string;
  alt_value?: string | null;
  alt_source?: string | null;
}

export interface PendingMetadata {
  document: Document;
  extracted_fields: Record<string, ExtractedField>;
}

// One page of the pending-metadata queue. The frontend asks for full rows,
// so every item is a PendingMetadata rather than the light projection.
export interface PendingMetadataPage {
  items: PendingMetadata[];
  total_available: number;
  limit: number;
  offset: number;
  response_mode: 'light' | 'full';
  warnings?: string[] | null;
  read_meta?: ReadMeta;
}

// --- Ingest (app backend) ---

export interface ParsedMetadataItem {
  title: string;
  date: string | null;
  project: string | null;
  codes: string[];
  version: string | null;
  doc_type: string | null;
  tags?: string[];
}

export interface ScanResultItem {
  file_path: string;
  file_hash: string;
  source_modified_at: string;
  source_type?: string | null;
  parsed_metadata: ParsedMetadataItem;
  sage_status: 'new' | 'modified' | 'unchanged' | 'no_adapter';
}

export interface ScanResponse {
  files: ScanResultItem[];
  warnings: string[];
  truncated?: boolean;
}

export interface IngestFileItem {
  sha256?: string | null;
  file_path: string;
  source_type: string;
  parsed_metadata?: ParsedMetadataItem;
  tier3_metadata?: Record<string, unknown> | null;
}

export interface IngestProgressEvent {
  event_type: 'progress';
  file_index: number;
  total_files: number;
  filename: string;
  stage: 'projection';
  status: 'started' | 'completed' | 'failed';
  document_id?: string;
  error?: string;
}

// One warning from post-ingest edge resolution (EdgeWarning in both API
// specs): a dropped edge, a lifecycle side effect that did not fully
// apply, or a withheld chain repair. `reason` is a machine-readable code
// from an extensible vocabulary enumerated in the specs.
export interface EdgeWarning {
  source: string;
  target: string;
  edge_type: string;
  reason: string;
  detail: string;
}

// One per-file failure from a batch ingest (BatchIngestFileError in both
// API specs). `file_index` is the file's zero-based position in the batch,
// the same index the progress events carry, and the only field that tells
// apart two same-named uploads; `source_path` is the file as the caller
// named it; `code` and `detail` are present only when the failure was a
// typed SAGE error.
export interface BatchIngestFileError {
  file_index: number;
  filename: string;
  source_path: string;
  message: string;
  code?: string;
  detail?: Record<string, unknown>;
}

// One file a batch stored whose processing then failed (BatchPipelineFailure in
// both API specs). The file is in the vault: it is not to be sent again.
export interface BatchPipelineFailure {
  file_index: number;
  filename: string;
  document_id: string;
  pipeline_error?: string | null;
}

export interface IngestSummaryEvent {
  event_type: 'summary';
  documents_created: { new: number; new_version: number };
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

// --- Auth (app backend) ---
//
// The backend-for-frontend's interactive sign-in surface, mirrored from the
// components of docs/fs/cas_app_api.openapi.yaml named on each interface.

/** Identity claims for the signed-in user. Mirrors UserClaims. */
export interface UserClaims {
  subject: string;
  name?: string | null;
  email?: string | null;
}

/** The caller's session state. Mirrors SessionInfoResponse. */
export interface SessionInfo {
  authenticated: boolean;
  user?: UserClaims | null;
}

/** The authorization URL to start interactive sign-in. Mirrors LoginChallengeResponse. */
export interface LoginChallenge {
  authorization_url: string;
  state: string;
}

// --- Batch ingest upload (SAGE documents:batch) ---
//
// Hand-mirrored from the SAGE Core API components in
// docs/fs/sage/sage_core_api.openapi.yaml: BatchIngestFileMetadata,
// BatchIngestParsedMetadata, BatchIngestUploadMetadata, DocumentsCreated,
// ProgressEvent, SummaryEvent, IngestPreview, DocTypeRequirements.
// Sent/consumed directly against POST /sage_vaults/{vault_id}/documents:batch,
// the hosted-profile bulk-ingest surface where the browser uploads file content
// (the server shares no filesystem with the client). Kept distinct from the
// app-backend Ingest* shapes above, which mirror the same-named components of
// docs/fs/cas_app_api.openapi.yaml: both endpoints deliver one wire shape today,
// but each specification publishes its own, so each has its own mirror.

export interface BatchIngestParsedMetadata {
  title?: string | null;
  date?: string | null;
  project?: string | null;
  codes?: string[] | null;
  version?: string | null;
  doc_type?: string | null;
  // Carried whole, so a tag containing a comma stays one tag. `codes` sets the
  // same field, so an entry supplying both is refused before any file lands.
  tags?: string[] | null;
}

export interface BatchIngestFileMetadata {
  sha256?: string | null;
  source_type: string;
  parsed_metadata?: BatchIngestParsedMetadata | null;
  // Validated against the metadata_schema the vault declares for this file's
  // resolved doc_type; a payload it rejects is that file's error, not the
  // batch's. A sibling of parsed_metadata, which carries only the Tier-1
  // fields a filename parser can supply.
  tier3_metadata?: Record<string, unknown> | null;
}

export interface BatchIngestUploadMetadata {
  files: BatchIngestFileMetadata[];
  infer_edges?: boolean;
  needs_review?: boolean;
  // Evaluate every uploaded file and persist nothing: the summary carries a
  // preview per file that would be ingested and an error per file that would
  // be refused. The bytes are still uploaded, and are discarded when the
  // stream ends, so a real run afterwards uploads them again.
  dry_run?: boolean;
  // The agent every document and production edge the batch writes records,
  // asserted and never verified, in place of the one the User-Agent names.
  agent?: string | null;
}

export interface BatchDocumentsCreated {
  new: number;
  new_version: number;
}

export interface BatchProgressEvent {
  event_type: 'progress';
  file_index: number;
  total_files: number;
  filename: string;
  stage: 'projection';
  status: 'started' | 'completed' | 'failed';
  document_id?: string;
  error?: string;
}

export interface DocTypeRequirements {
  doc_type: string;
  is_declared: boolean;
  has_metadata_schema: boolean;
  declared_tier3_fields: string[];
  required_tier3_fields: string[];
  unique_tier3_fields: string[];
  // The declared unique fields enforced now; null where not evaluated.
  active_unique_tier3_fields?: string[] | null;
  permitted_source_types: string[] | null;
}

// What one file would have done, returned in place of a document under a dry
// run. `dry_run` is the discriminator and is always true.
export interface IngestPreview {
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
  // Echo of the request flag. When true every creation and edge count above is
  // zero by construction; error_count is not, since a file the batch would have
  // refused is counted there on a dry run exactly as on a real one.
  dry_run?: boolean;
  // One entry per file the batch evaluated successfully, in batch order. A file
  // that would have been refused appears in `errors` instead, so the two lists
  // together account for the batch. Present only on a dry run.
  previews?: IngestPreview[] | null;
}

export type BatchIngestEvent = BatchProgressEvent | BatchSummaryEvent;

// --- Vault Config ---

export interface VaultIdentityConfig {
  id: string;
  name: string;
  description: string | null;
  owner: string;
  storage_root: string;
  brain_root: string;
  visibility: string;
  timezone: string;
}

export interface DocTypeConfig {
  value: string;
  label: string;
  description?: string | null;
  source_types?: string[] | null;
}

export interface LifecycleStateConfig {
  value: string;
  label: string;
  description?: string | null;
  is_terminal?: boolean;
  satisfies_dependency?: boolean | null;
  // Per CAS-ADR-054: the doc_types the state applies to; absent or null
  // applies it to every doc_type.
  doc_types?: string[] | null;
}

export interface LifecycleTransitionConfig {
  from_state: string;
  action: string;
  to_state: string;
  semantics?: string | null;
  creates_edge?: string | null;
  // Per CAS-ADR-054: the doc_types the transition applies to; absent or null
  // applies it to every doc_type.
  doc_types?: string[] | null;
}

export interface LifecycleConfig {
  base_states_required: boolean;
  states: LifecycleStateConfig[];
  transitions: LifecycleTransitionConfig[];
}

// Per CAS-ADR-030: vault-scope abstraction config carries enabled +
// token-budget tuning. The provider and model identifier live in the
// stack-wide sage/config.yaml.
export interface VaultAbstractionConfig {
  enabled: boolean;
  max_abstract_tokens?: number;
  base_abstract_tokens?: number;
  tokens_per_word?: number;
}


export interface VaultConfig {
  config_version?: string;
  vault: VaultIdentityConfig;
  document_types: { doc_types: DocTypeConfig[] };
  lifecycle: LifecycleConfig;
  adapter_defaults?: Record<string, unknown>;
  metadata_extraction: Record<string, unknown>;
  edge_inference: Record<string, unknown>;
  abstraction: VaultAbstractionConfig;
  retrieval_health?: Record<string, unknown> | null;
}

// The creation-time scaffold, as served by the default-config endpoint. The
// client fills the two identity fields the server cannot know and forwards
// the rest untouched, so the type says only that much: a structural mirror
// of the scaffold here would be the second copy that endpoint removes.
export type DefaultVaultConfig = {
  vault: { name: string; owner: string; [key: string]: unknown };
  [key: string]: unknown;
};

// Body of a vault config update: any subset of sections, each replacing the
// persisted section whole. `dry_run` evaluates the update and persists nothing.
export interface UpdateVaultConfigRequest {
  edge_type_registry?: {
    entries: {
      edge_type: string;
      description: string;
      resolution_policy: 'none' | 'transitive_source' | 'transitive_target' | 'transitive_both';
      writable?: boolean;
    }[];
  };
  vault?: VaultIdentityConfig;
  document_types?: { doc_types: DocTypeConfig[] };
  lifecycle?: LifecycleConfig;
  adapter_defaults?: Record<string, unknown>;
  metadata_extraction?: Record<string, unknown>;
  edge_inference?: Record<string, unknown>;
  abstraction?: VaultAbstractionConfig;
  retrieval_health?: Record<string, unknown> | null;
  timing?: Record<string, unknown> | null;
  expected_config_version?: string;
  dry_run?: boolean;
}

// The top-level config sections a dry-run update would change.
export interface VaultConfigPreview {
  changed_sections: string[];
}

// A declared unique tier3 field whose index is in place.
export interface Tier3UniquenessActivation {
  doc_type: string;
  field: string;
}

// A value held by more than one chain head, keeping its declaration unenforced.
export interface Tier3UniquenessCollision {
  doc_type: string;
  field: string;
  value: unknown;
  document_ids: string[];
}

export interface UpdateConfigResponse {
  status: string;
  vault_id: string;
  config_version?: string | null;
  warnings: string[];
  dry_run?: boolean;
  preview?: VaultConfigPreview | null;
  tier3_uniqueness_activations?: Tier3UniquenessActivation[];
  tier3_uniqueness_collisions?: Tier3UniquenessCollision[];
}

// --- Metadata update (CAS-ADR-028 ops-object shape) ---

export interface ListFieldPatch {
  add?: string[];
  remove?: string[];
}

export interface Tier3Patch {
  set?: Record<string, unknown>;
  unset?: string[];
}

export interface UpdateMetadataRequest {
  title?: string;
  version_label?: string;
  project?: string;
  tags?: ListFieldPatch;
  doc_type?: string;
  authority_scope?: string;
  document_date?: string;
  tier3_metadata?: Tier3Patch;
  // Optimistic-concurrency token (CAS-ADR-038).
  expected_version?: string | null;
  dry_run?: boolean;
}

// --- Bulk operations (CAS-ADR-028 ops-object shape) ---

// --- Document actions and staging-edge review ---

export interface OpenDocumentResponse {
  opened: boolean;
  path: string;
}

export interface DocumentDownloadUrlResponse {
  processing_coverage?: ProcessingCoverage;
  download_url: string;
  warnings?: string[] | null;
}

// Body that resolves a staging edge. `agent` names the agent asserting a
// confirmation; a dismissal records none.
export interface StagingEdgeUpdateRequest {
  action: 'confirm' | 'dismiss';
  agent?: string | null;
}

export interface StagingEdgeConfirmResponse {
  confirmed: boolean;
  staging_edge_id: string;
  production_edge_id: string;
}

export interface StagingEdgeDismissResponse {
  dismissed: boolean;
  staging_edge_id: string;
}

// Body of a vault creation request; `config` is a whole vault configuration.
export interface CreateVaultRequest {
  config: Record<string, unknown>;
}

export interface BulkItemErrorEnvelope {
  error: string;
  message: string;
  detail?: unknown;
}

// One field-level delta a dry run reports it would persist; `path` is dotted
// for nested keys.
export interface FieldChange {
  path: string;
  before?: unknown;
  after?: unknown;
}

export interface BulkLifecycleItem {
  document_id: string;
  action: string;
  successor_id?: string | null;
  // Required by `relocate`, refused by every other action.
  relocated_to?: RelocationPointer | null;
}

export interface BulkLifecycleItemResult {
  document_id?: string;
  status: 'success' | 'error';
  document?: Document | null;
  warnings?: string[] | null;
  error?: BulkItemErrorEnvelope | null;
  // Populated under dry_run only.
  changes?: FieldChange[] | null;
  // The supersedes edge a `supersede` item produces.
  created_edge?: Edge | null;
}

export interface BulkLifecycleRequest {
  items: BulkLifecycleItem[];
  response_mode?: 'light' | 'full' | null;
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

export interface BulkMetadataItem {
  document_id: string;
  title?: string;
  version_label?: string;
  project?: string;
  tags?: ListFieldPatch;
  doc_type?: string;
  authority_scope?: string;
  document_date?: string;
  tier3_metadata?: Tier3Patch;
  expected_version?: string | null;
}

export interface BulkMetadataItemResult {
  document_id?: string;
  status: 'success' | 'error';
  document?: Document | null;
  warnings?: string[] | null;
  error?: BulkItemErrorEnvelope | null;
  // Populated under dry_run only.
  changes?: FieldChange[] | null;
}

export interface BulkMetadataRequest {
  items: BulkMetadataItem[];
  response_mode?: 'light' | 'full' | null;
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

export interface BulkLinkItem {
  source_id: string;
  // Required for every edge type except `retracts`.
  target_id?: string | null;
  edge_type: string;
  // Required for transitive_source, transitive_both, and `retracts`.
  source_valid_from_version?: string | null;
  // Required for transitive_target and transitive_both.
  target_valid_from_version?: string | null;
  // Required for `retracts` only; must identify an existing edge.
  retracted_edge_id?: string | null;
  notes?: string;
  rationale?: string;
  rationale_kind?: string | null;
  synced_from_version?: string | null;
  synced_from_content_hash?: string | null;
}

export interface BulkLinkItemResult {
  source_id: string;
  target_id?: string | null;
  edge_type: string;
  status: 'success' | 'error';
  edge?: Edge | null;
  created?: boolean;
  existing_rationale?: string | null;
  error?: BulkItemErrorEnvelope | null;
}

export interface BulkLinkRequest {
  items: BulkLinkItem[];
  response_mode?: 'light' | 'full' | null;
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

// --- Maintenance / Reabstract (T-0117 / T-0134) ---

// Per-document outcome classification in a ReabstractReport.
// Mirrors sage/models/enums.py::ReabstractOutcome.
export type ReabstractOutcome =
  | 'success'
  | 'skipped_pdf'
  | 'llm_failure'
  | 'still_skipped'
  | 'timeout'
  | 'interrupted'
  | 'dispatch_failed'
  | 'no_readable_text';

// The five failure outcomes that count toward failed_count. Anything
// rendered as a failure keys on this rather than on 'llm_failure' alone:
// failed_count counts all five, so filtering to one of them shows a
// non-zero count above an empty list. 'no_readable_text' is not one: like
// 'skipped_pdf', it is reported without dispatch and counted apart.
export const REABSTRACT_FAILURE_OUTCOMES: readonly ReabstractOutcome[] = [
  'llm_failure',
  'still_skipped',
  'timeout',
  'interrupted',
  'dispatch_failed',
];

// Request body for POST /sage_vaults/{vault_id}/maintenance/reabstract-deferred.
export interface ReabstractRequest {
  // When false (default), source_type=pdf documents are skipped.
  include_pdf?: boolean;
}

// Per-document outcome record appearing in ReabstractReport.entries and
// ReabstractSummaryEvent.entries.
export interface ReabstractReportEntry {
  document_id: string;
  outcome: ReabstractOutcome;
  // Failure description when outcome is one of REABSTRACT_FAILURE_OUTCOMES;
  // absent or null otherwise (the summary event omits null keys).
  error_message?: string | null;
  // Seconds from the dispatch attempt until rejection or the end of the wait;
  // absent or null for skipped_pdf and no_readable_text.
  elapsed_seconds?: number | null;
}

// Aggregate report returned at the end of a reabstract run (also the
// payload of ReabstractSummaryEvent, sans the event_type discriminator).
// Length(entries) === reabstracted_count + skipped_pdf_count +
// no_readable_text_count + failed_count.
export interface ReabstractReport {
  vault_id: string;
  reabstracted_count: number;
  skipped_pdf_count: number;
  // Documents whose recorded coverage says their projection holds no
  // readable text; reported without dispatch and not failures. Optional in
  // the contract (default 0).
  no_readable_text_count?: number;
  failed_count: number;
  entries: ReabstractReportEntry[];
}

// SSE progress for reabstract-deferred. Each attempted document emits 'started'
// before dispatch, then its outcome after dispatch rejection or the wait ends.
// An excluded PDF and a document with no readable text emit only 'skipped'.
// `processed` counts outcome events.
export interface ReabstractProgressEvent {
  event_type: 'progress';
  processed: number;
  total: number;
  current_document_id: string;
  current_title: string;
  status: 'started' | 'completed' | 'failed' | 'skipped';
  // Set on 'completed' / 'failed' / 'skipped'; omitted on 'started'.
  outcome?: ReabstractOutcome | null;
  // Set on every 'failed' event and on a 'skipped' event whose outcome is
  // 'still_skipped'; omitted on 'started', 'completed', skipped_pdf and
  // no_readable_text.
  error?: string | null;
  // Set on 'completed', 'failed', and the 'still_skipped' form of 'skipped';
  // measures only the dispatch attempt for dispatch_failed.
  // Omitted on 'started', skipped_pdf and no_readable_text (never dispatched).
  elapsed_seconds?: number | null;
}

// SSE 'summary' event for reabstract-deferred (T-0134). Emitted once at
// stream end. Payload (sans event_type) is structurally ReabstractReport.
export interface ReabstractSummaryEvent {
  event_type: 'summary';
  vault_id: string;
  reabstracted_count: number;
  skipped_pdf_count: number;
  no_readable_text_count?: number;
  failed_count: number;
  entries: ReabstractReportEntry[];
}

export type ReabstractEvent = ReabstractProgressEvent | ReabstractSummaryEvent;

// Optional request body of POST .../documents/{document_id}/reabstract and
// .../recompute-pipeline: why the document is processed again although its
// allowance is spent or was opened for another scope (1 to 512 characters).
export interface ReprocessingRequest {
  reprocessing_decision?: string | null;
}

// Fire-and-forget acknowledgement returned by
// POST /sage_vaults/{vault_id}/documents/{document_id}/reabstract.
// The abstract is regenerated by a background job, not by the call itself;
// poll getDocument until pipeline_status leaves 'abstraction_in_progress' to
// observe the terminal outcome.
export interface ReabstractStartedResponse {
  status: 'reabstract_started';
  document_id: string;
  dispatched_at: string;
}

// Postgres content-store VACUUM report. Returned by
// POST /sage_vaults/{vault_id}/maintenance/optimize-content-store. The pre/post
// version and fragment fields map to Postgres MVCC internals (dead tuples and
// relation pages); the app renders only bytes reclaimed and dead rows removed.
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
