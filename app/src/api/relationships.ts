import { traverse } from './graph';
import type { DocumentSummary, TraversalNode, TraverseRequest } from './types';

export interface AdditionalCount {
  document: DocumentSummary;
  type: string;
  count: number;
}

// Core collapses each neighbor to one representative edge. A filtered walk
// can recover another type, but cannot reconstruct every path of a mixed walk.
// Keep the remaining counts separate from rows with known IDs and anchors.
export async function relationships(vaultId: string, request: TraverseRequest) {
  const result = await traverse(vaultId, request);
  const nodes = [...result.nodes];
  const seen = new Set(nodes.map(node => node.edge.id));
  const otherTypes = new Set<string>();
  const missing = new Map<string, Map<string, AdditionalCount>>();
  for (const node of nodes) {
    for (const [type, total] of Object.entries(node.edge_counts ?? {})) {
      const count = total - Number(type === node.edge.edge_type);
      if (count <= 0) continue;
      if (type !== node.edge.edge_type) otherTypes.add(type);
      if (!missing.has(type)) missing.set(type, new Map());
      missing.get(type)!.set(node.document.id, { document: node.document, type, count });
    }
  }

  const types = Array.from(otherTypes);
  // Bound concurrent requests and avoid one request per neighbor.
  for (let i = 0; i < types.length; i += 4) {
    const batch = types.slice(i, i + 4);
    const replies = await Promise.allSettled(batch.map(edge_type =>
      traverse(vaultId, { ...request, edge_type, debug: false }),
    ));
    for (const [index, reply] of replies.entries()) {
      if (reply.status === 'rejected') continue;
      const type = batch[index];
      const group = missing.get(type)!;
      for (const node of reply.value.nodes) {
        const row = group.get(node.document.id);
        if (!row || node.edge.edge_type !== type || seen.has(node.edge.id)) continue;
        seen.add(node.edge.id);
        nodes.push(node);
        if (--row.count === 0) group.delete(node.document.id);
      }
    }
  }
  return { ...result, nodes, counts: Array.from(missing.values()).flatMap(group => [...group.values()]) };
}

// For a one-hop walk the far endpoint identifies the neighbor even when
// the literal near endpoint is an earlier version of the displayed document.
export function neighborIds(nodes: TraversalNode[]): Map<string, string> {
  return new Map(nodes.map(n => [n.edge.id, n.document.id]));
}
