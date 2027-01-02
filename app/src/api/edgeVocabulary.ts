import { apiGet, pathSegment } from './client';
import type { EdgeDefinition, EdgeVocabulary, ResolutionPolicy } from './types';

export type { EdgeDefinition };

// A description is blank when it holds no character outside Unicode
// White_Space. That is the server's rule; String.prototype.trim() also
// strips U+FEFF, which the server accepts.
const NOT_BLANK = /\P{White_Space}/u;

// The policies a new edge can be given anchors for.
const CREATABLE: ResolutionPolicy[] = ['none', 'transitive_source', 'transitive_target', 'transitive_both'];

export function canCreate(entry?: EdgeDefinition): entry is EdgeDefinition {
  return entry?.writable === true && CREATABLE.includes(entry.resolution_policy);
}

export function canConfirm(entry?: EdgeDefinition): boolean {
  return canCreate(entry) && entry.edge_type !== 'supersedes';
}

export async function discoverEdges(vaultId: string): Promise<Map<string, EdgeDefinition>> {
  const { entries } = await apiGet<EdgeVocabulary>(
    `/sage_vaults/${pathSegment(vaultId)}/edge-types`,
  );
  const definitions = new Map<string, EdgeDefinition>();
  for (const entry of entries) {
    if (typeof entry.edge_type !== 'string' || !entry.edge_type.trim() ||
        typeof entry.description !== 'string' || !NOT_BLANK.test(entry.description) ||
        definitions.has(entry.edge_type)) {
      throw new Error('Invalid or duplicate edge definition.');
    }
    definitions.set(entry.edge_type, entry);
  }
  return definitions;
}
