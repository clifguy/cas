// Typed client wrappers for the SAGE Core API maintenance surface (T-0117).
//
// startReabstract — SSE-streamed POST against
//   /sage_vaults/{vault_id}/maintenance/reabstract-deferred. Shape mirrors
//   startIngestion in app/src/api/ingest.ts: caller passes an onEvent
//   callback that is invoked for each parsed progress / summary event.
// getDeferredCount — catalog discover filtered by
//   pipeline_status='abstraction_skipped'; returns total_available so the
//   Maintenance panel can size the worklist without fetching rows.

import { apiPost, apiStream, readSSEStream, pathSegment } from './client';
import type { DiscoverRequest, DiscoverResponse, OptimizeContentStoreReport, PipelineStatus, ReabstractEvent, ReabstractRequest } from './types';

// Every event the stream publishes, or this does not compile.
const REABSTRACT_EVENTS: Record<ReabstractEvent['event_type'], true> = {
  progress: true,
  summary: true,
};

function isReabstractEvent(data: Record<string, unknown>): boolean {
  return Object.hasOwn(REABSTRACT_EVENTS, String(data.event_type));
}

/**
 * Start a reabstract-deferred run via SSE stream. Calls onEvent for each
 * 'progress' (per-document) and 'summary' (final) event. Resolves when the
 * stream ends. Rejects with ApiError before opening the stream if the route
 * returns 404 (vault_not_found), 409 (reabstract_already_in_flight) or 503
 * (vault_unavailable).
 */
export async function startReabstract(
  vaultId: string,
  onEvent: (event: ReabstractEvent) => void,
  signal?: AbortSignal,
  includePdf: boolean = false,
): Promise<void> {
  const stream = await apiStream(
    `/sage_vaults/${pathSegment(vaultId)}/maintenance/reabstract-deferred`,
    { include_pdf: includePdf } satisfies ReabstractRequest,
    signal,
  );

  await readSSEStream(stream, (data) => {
    if (isReabstractEvent(data)) {
      onEvent(data as unknown as ReabstractEvent);
    } else {
      console.warn('[reabstract] Unexpected SSE event:', data);
    }
  });
}

/**
 * Count deferred-abstract documents in a vault. Uses the existing discover
 * surface with a `pipeline_status='abstraction_skipped'` filter and reads
 * total_available, so no SAGE-side endpoint is needed.
 */
export async function getDeferredCount(vaultId: string): Promise<number> {
  const resp = await apiPost<DiscoverResponse>(
    `/sage_vaults/${pathSegment(vaultId)}/discover`,
    {
      mode: 'catalog',
      filters: { pipeline_status: 'abstraction_skipped' satisfies PipelineStatus },
      limit: 1,
    } satisfies DiscoverRequest,
  );
  return resp.total_available ?? 0;
}

/**
 * Reclaim disk in the vault's content store. Synchronous JSON POST: the backend
 * runs VACUUM (FULL, ANALYZE) on the content-store table — removing dead row
 * versions and returning free space to the OS — and sends the pre/post snapshot
 * back in one shot. The body is empty; VACUUM has no age threshold, so there is
 * no caller-tunable parameter.
 */
export async function startOptimizeContentStore(
  vaultId: string,
): Promise<OptimizeContentStoreReport> {
  return apiPost<OptimizeContentStoreReport>(
    `/sage_vaults/${pathSegment(vaultId)}/maintenance/optimize-content-store`,
    {},
  );
}
