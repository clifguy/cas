import { ApiError, apiPost, apiStream, apiUploadStream, readSSEStream, pathSegment } from './client';
import type {
  ScanResponse,
  IngestFileItem,
  IngestEvent,
  BatchIngestEvent,
  BatchUploadTooLargeErrorDetail,
  BatchIngestUploadForm,
  BatchIngestUploadMetadata,
  ScanRequest,
  SourceType,
  AppIngestRequest,
} from './types';

export async function scanDirectory(
  vaultId: string,
  directory: string,
  maxDepth?: number,
): Promise<ScanResponse> {
  return apiPost<ScanResponse>('/app/scan', {
    vault_id: vaultId,
    directory,
    max_depth: maxDepth ?? null,
  } satisfies ScanRequest);
}

export type { IngestEvent };

// Every event the two ingest streams publish, or this does not compile.
const INGEST_EVENTS: Record<(IngestEvent | BatchIngestEvent)['event_type'], true> = {
  progress: true,
  summary: true,
};

function isIngestEvent(data: Record<string, unknown>): boolean {
  return Object.hasOwn(INGEST_EVENTS, String(data.event_type));
}

/**
 * Start a batch ingestion via SSE stream. Calls onEvent for each progress
 * and summary event. Returns a promise that resolves when the stream ends.
 */
export async function startIngestion(
  vaultId: string,
  files: IngestFileItem[],
  onEvent: (event: IngestEvent) => void,
  signal?: AbortSignal,
  inferEdges: boolean = false,
): Promise<void> {
  const stream = await apiStream('/app/ingest', {
    vault_id: vaultId,
    files,
    infer_edges: inferEdges,
  } satisfies AppIngestRequest, signal);

  await readSSEStream(stream, (data) => {
    if (isIngestEvent(data)) {
      onEvent(data as unknown as IngestEvent);
    } else {
      console.warn('[ingest] Unexpected SSE event:', data);
    }
  });
}

// --- Cloud upload bulk-ingest (SAGE documents:batch) ---

/**
 * Map a filename to its SAGE source_type by extension, or null when no enabled
 * adapter handles it. The adapters handle markdown / docx / xlsx / pptx / pdf /
 * structured_data / image / audio / video; the browser must supply source_type per
 * file because, unlike the directory scan, there is no server-side adapter
 * detection on an upload.
 */
export function sourceTypeForFilename(name: string): SourceType | null {
  const dot = name.lastIndexOf('.');
  const ext = dot === -1 ? '' : name.slice(dot + 1).toLowerCase();
  switch (ext) {
    case 'md':
    case 'markdown':
      return 'markdown';
    case 'docx':
    case 'dotx':
      return 'docx';
    case 'xlsx':
      return 'xlsx';
    case 'pptx':
    case 'potx':
      return 'pptx';
    case 'pdf':
      return 'pdf';
    case 'json':
    case 'jsonl':
    case 'yaml':
    case 'yml':
    case 'toml':
    case 'xml':
    case 'csv':
    case 'tsv':
      return 'structured_data';
    case 'png':
    case 'jpg':
    case 'jpeg':
    case 'gif':
    case 'webp':
    case 'heic':
    case 'heif':
    case 'tif':
    case 'tiff':
      return 'image';
    case 'mp3':
    case 'm4a':
    case 'wav':
    case 'flac':
    case 'ogg':
    case 'oga':
    case 'opus':
      return 'audio';
    case 'mp4':
    case 'm4v':
    case 'mov':
    case 'webm':
    case 'mkv':
      return 'video';
    default:
      return null;
  }
}

// The server's default byte ceiling for one batch upload, restated so that a
// selection can be checked before it is sent. The server decides: a deployment
// may set another, and the upload's own framing counts there too. The Python
// suite holds this to the server's default.
export const MAX_BATCH_UPLOAD_BYTES = 524288000;

const MEGABYTE = 1024 * 1024;

function uploadLimit(bytes: number): string {
  const amount = bytes % MEGABYTE === 0 ? `${bytes / MEGABYTE} MB`
    : bytes % 1024 === 0 ? `${(bytes / 1024).toLocaleString('en-US')} KB`
    : `${bytes.toLocaleString('en-US')} ${bytes === 1 ? 'byte' : 'bytes'}`;
  return `One upload can hold ${amount}. Send the files in smaller groups.`;
}

/** Why a selection is too large to upload, in words for the page, or null. */
export function oversizeSelection(files: File[]): string | null {
  const total = files.reduce((sum, file) => sum + file.size, 0);
  if (total <= MAX_BATCH_UPLOAD_BYTES) return null;
  // Rounded up so that the two never read as equal.
  return `These files are ${Math.ceil(total / MEGABYTE)} MB together. ${uploadLimit(MAX_BATCH_UPLOAD_BYTES)}`;
}

// The seconds are the server's own limit; the Python suite holds the two equal.
const PAUSED_UPLOAD =
  'The upload paused for 30 seconds, so it was ended and nothing was added. You can send the files again.';

/** The server's refusal of an upload itself in the page's words; any other error as it is. */
export function inPlainWords(err: unknown): unknown {
  if (!(err instanceof ApiError)) return err;
  if (err.code === 'request_body_timeout') return new ApiError(err.code, PAUSED_UPLOAD, err.detail);
  if (err.code !== 'batch_upload_too_large') return err;
  const { max_bytes } = err.detail as BatchUploadTooLargeErrorDetail;
  return new ApiError(err.code, `The upload is too large. ${uploadLimit(max_bytes)}`, err.detail);
}

export interface UploadFileItem {
  file: File;
  source_type: string;
}

export interface UploadBatchOptions {
  inferEdges?: boolean;
  needsReview?: boolean;
  dryRun?: boolean;
}

/**
 * Upload file content to the SAGE batch-ingest endpoint as multipart/form-data
 * and stream the per-file progress and final summary back via SSE. The cloud
 * (hosted) analogue of startIngestion: there the browser holds the files and
 * the server shares no filesystem, so content is delivered by upload rather
 * than by path. The `metadata.files` array aligns by position with the uploaded
 * `files` parts. Calls onEvent for each progress and summary event; resolves
 * when the stream ends.
 */
export async function uploadBatchIngest(
  vaultId: string,
  items: UploadFileItem[],
  onEvent: (event: BatchIngestEvent) => void,
  signal?: AbortSignal,
  { inferEdges = false, needsReview = true, dryRun = false }: UploadBatchOptions = {},
): Promise<void> {
  const metadata: BatchIngestUploadMetadata = {
    infer_edges: inferEdges,
    needs_review: needsReview,
    dry_run: dryRun,
    files: items.map((item) => ({ source_type: item.source_type })),
  };

  const form = new FormData();
  for (const item of items) {
    form.append('files' satisfies keyof BatchIngestUploadForm, item.file, item.file.name);
  }
  form.append('metadata' satisfies keyof BatchIngestUploadForm, JSON.stringify(metadata));

  const stream = await apiUploadStream(
    `/sage_vaults/${pathSegment(vaultId)}/documents:batch`,
    form,
    signal,
  );

  await readSSEStream(stream, (data) => {
    if (isIngestEvent(data)) {
      onEvent(data as unknown as BatchIngestEvent);
    } else {
      console.warn('[ingest] Unexpected batch SSE event:', data);
    }
  });
}

// --- Profile detection ---

export type IngestProfile = 'hosted' | 'co-located';

/**
 * A directory path that cannot exist, used only to probe the deployment
 * profile. In the hosted profile /app/scan reports local_profile_only before
 * touching the filesystem; in the co-located profile it rejects this path as
 * invalid_directory after an existence check, walking nothing.
 */
export const PROFILE_PROBE_PATH = '/__cas_ingest_profile_probe__';

/**
 * Decide which bulk-ingest affordance the Ingest view should render. A
 * `?profile=hosted|colocated` (or `co-located`) URL override wins when present
 * (used by the browser e2e and for manual smoke-testing); otherwise probe
 * /app/scan with a non-existent sentinel path and key on the local_profile_only
 * signal. The co-located profile keeps the directory-path scan; the hosted
 * profile shows the upload affordance.
 *
 * A probe refused with auth_required rejects with that error rather than
 * resolving: a lapsed session says nothing about the deployment profile, and
 * the refusal has already returned the app to sign-in.
 */
export async function detectIngestProfile(vaultId: string): Promise<IngestProfile> {
  const override = new URLSearchParams(window.location.search).get('profile');
  if (override === 'hosted') return 'hosted';
  if (override === 'colocated' || override === 'co-located') return 'co-located';

  try {
    await apiPost('/app/scan', {
      vault_id: vaultId,
      directory: PROFILE_PROBE_PATH,
      max_depth: null,
    } satisfies ScanRequest);
    return 'co-located';
  } catch (err) {
    if (err instanceof ApiError && err.code === 'local_profile_only') {
      return 'hosted';
    }
    if (err instanceof ApiError && err.code === 'auth_required') {
      throw err;
    }
    return 'co-located';
  }
}
