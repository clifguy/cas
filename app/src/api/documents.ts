import { apiGet, apiPost, pathSegment } from './client';
import type {
  BulkMetadataItem,
  BulkMetadataItemResult,
  BulkMetadataRequest,
  BulkMetadataResponse,
  Document,
  DocumentDownloadUrlResponse,
  OpenDocumentResponse,
  ReabstractStartedResponse,
  ReprocessingRequest,
} from './types';

export async function getDocument(vaultId: string, documentId: string): Promise<Document> {
  return apiGet<Document>(`/sage_vaults/${pathSegment(vaultId)}/documents/${pathSegment(documentId)}`);
}

export async function updateMetadata(
  vaultId: string,
  documentId: string,
  body: Omit<BulkMetadataItem, 'document_id'>,
): Promise<Document> {
  // CAS-ADR-029 v4 plural-noun: single endpoint POST /sage_vaults/{id}/metadata
  // takes an items array; the singleton-shaped caller signature is preserved
  // by wrapping the body as a length-1 items collection and unwrapping the
  // per-item result envelope.
  const response = await apiPost<BulkMetadataResponse>(
    `/sage_vaults/${pathSegment(vaultId)}/metadata`,
    { items: [{ document_id: documentId, ...body }] } satisfies BulkMetadataRequest,
  );
  const item: BulkMetadataItemResult | undefined = response.results[0];
  if (!item || item.status !== 'success' || !item.document) {
    const err = item?.error;
    throw new Error(err ? `${err.error}: ${err.message}` : 'update_metadata failed');
  }
  return item.document;
}

export async function openDocument(
  vaultId: string,
  documentId: string,
): Promise<OpenDocumentResponse> {
  return apiPost<OpenDocumentResponse>(`/sage_vaults/${pathSegment(vaultId)}/documents/${pathSegment(documentId)}/open`, {});
}

// Cloud-profile browser delivery: SAGE mints a short-lived, pre-authenticated
// URL from which the browser fetches the source file directly, so the bytes
// never transit SAGE or the BFF (CAS-ADR-043).
export async function getDocumentDownloadUrl(
  vaultId: string,
  documentId: string,
): Promise<DocumentDownloadUrlResponse> {
  return apiGet<DocumentDownloadUrlResponse>(`/sage_vaults/${pathSegment(vaultId)}/documents/${pathSegment(documentId)}/download-url`);
}

// Binding-agnostic browser delivery (CAS-ADR-043): the same-origin BFF streams
// the retained source bytes chunk-by-chunk from the vault-source store, so a
// document whose backing binding cannot presign a download URL can still be
// fetched by the browser. Returns the relative content-route path for direct
// navigation, which preserves the streamed, non-buffered delivery the proxy
// provides (fetching to a Blob first would buffer the whole file in memory).
export function documentContentUrl(vaultId: string, documentId: string): string {
  return `/sage_vaults/${pathSegment(vaultId)}/documents/${pathSegment(documentId)}/content`;
}

// Regenerate a single document's semantic abstract. Fire-and-forget: SAGE
// enqueues the re-abstraction against its shared per-document queue and returns
// immediately, so the caller polls getDocument until pipeline_status leaves
// 'abstraction_in_progress'. Works on any document whose indexing finished, a
// complete one included (e.g. to refresh a stale abstract after a model swap). A call made
// while the document is being processed, by an ingest or another call, rejects with a 409
// ApiError (code 'reabstract_document_already_in_flight'). A document whose
// abstract allowance is spent rejects with 'processing_allowance_unavailable';
// a new reprocessingDecision opens one more.
export async function reabstractDocument(
  vaultId: string,
  documentId: string,
  reprocessingDecision?: string,
): Promise<ReabstractStartedResponse> {
  const body: ReprocessingRequest =
    reprocessingDecision === undefined ? {} : { reprocessing_decision: reprocessingDecision };
  return apiPost<ReabstractStartedResponse>(
    `/sage_vaults/${pathSegment(vaultId)}/documents/${pathSegment(documentId)}/reabstract`,
    body,
  );
}
