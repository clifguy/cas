import { apiGet, pathSegment } from './client';
import type { ResolutionPolicy } from './types';

export interface EdgeDefinition {
  edge_type: string;
  origin: 'standard' | 'auxiliary' | 'legacy';
  description: string;
  resolution_policy: ResolutionPolicy;
  writable: boolean;
}

export function canCreate(entry?: EdgeDefinition): entry is EdgeDefinition {
  return entry?.writable === true &&
    ['none', 'transitive_source', 'transitive_target', 'transitive_both'].includes(entry.resolution_policy);
}

export async function discoverEdges(vaultId: string): Promise<Map<string, EdgeDefinition>> {
  const { entries } = await apiGet<{ entries: EdgeDefinition[] }>(
    `/sage_vaults/${pathSegment(vaultId)}/edge-types`,
  );
  const definitions = new Map<string, EdgeDefinition>();
  for (const entry of entries) {
    if (typeof entry.edge_type !== 'string' || !entry.edge_type.trim() ||
        typeof entry.description !== 'string' || !entry.description.trim() ||
        !['standard', 'auxiliary', 'legacy'].includes(entry.origin) ||
        definitions.has(entry.edge_type)) {
      throw new Error('Invalid or duplicate edge definition.');
    }
    definitions.set(entry.edge_type, entry);
  }
  return definitions;
}
