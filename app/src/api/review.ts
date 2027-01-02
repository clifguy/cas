import { apiGet, apiPost, pathSegment, queryString } from './client';
import type {
  PendingMetadataPage,
  PendingMetadataQuery,
  StagingEdge,
  StagingEdgeConfirmResponse,
  StagingEdgeDismissResponse,
  StagingEdgeListResponse,
  StagingEdgeUpdateRequest,
} from './types';

// The largest page the queue serves.
const PENDING_METADATA_PAGE_SIZE = 100;

// The whole queue as full rows: the review table needs each document's
// extracted-field annotations, which the light projection omits, and acts on
// every pending document, so a queue longer than one page is read page by
// page. An empty page ends the read even if the total says more remain, since
// confirmations elsewhere can shrink the queue between pages.
export async function listPendingMetadata(vaultId: string): Promise<PendingMetadataPage> {
  const items: PendingMetadataPage['items'] = [];
  let page: PendingMetadataPage;
  do {
    const query = {
      limit: PENDING_METADATA_PAGE_SIZE,
      offset: items.length,
      response_mode: 'full',
    } satisfies PendingMetadataQuery;
    page = await apiGet<PendingMetadataPage>(
      `/sage_vaults/${pathSegment(vaultId)}/pending-metadata?${queryString(query)}`,
    );
    items.push(...page.items);
  } while (page.items.length > 0 && items.length < page.total_available);
  return { ...page, items, offset: 0, limit: items.length };
}

export async function listStagingEdges(vaultId: string): Promise<StagingEdge[]> {
  return (await apiGet<StagingEdgeListResponse>(`/sage_vaults/${pathSegment(vaultId)}/staging-edges`)).items;
}

// One operation resolves a staging edge either way, so the response type
// follows from the action sent.
function stagingEdgePath(vaultId: string, edgeId: string): string {
  return `/sage_vaults/${pathSegment(vaultId)}/staging-edges/${pathSegment(edgeId)}`;
}

export async function confirmStagingEdge(
  vaultId: string,
  edgeId: string,
): Promise<StagingEdgeConfirmResponse> {
  const body: StagingEdgeUpdateRequest = { action: 'confirm' };
  return apiPost<StagingEdgeConfirmResponse>(stagingEdgePath(vaultId, edgeId), body);
}

export async function dismissStagingEdge(
  vaultId: string,
  edgeId: string,
): Promise<StagingEdgeDismissResponse> {
  const body: StagingEdgeUpdateRequest = { action: 'dismiss' };
  return apiPost<StagingEdgeDismissResponse>(stagingEdgePath(vaultId, edgeId), body);
}
