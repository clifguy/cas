import { useEffect, useState } from 'react';
import { canCreate, discoverEdges, type EdgeDefinition } from './api/edgeVocabulary';

export function edgeHint(entry?: EdgeDefinition): string {
  if (!entry) return 'Undiscovered · unavailable for creation';
  return [entry.origin, entry.description, !canCreate(entry) && 'unavailable for creation']
    .filter(Boolean).join(' · ');
}

// Each view is keyed by vault. A refresh invalidates the old snapshot before
// the request starts, even if the next request fails or completes out of order.
export function useEdgeVocabulary(vaultId: string) {
  const [generation, setGeneration] = useState(0);
  const [entries, setEntries] = useState(new Map<string, EdgeDefinition>());
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  function refresh() {
    setEntries(new Map());
    setError('');
    setLoading(true);
    setGeneration(n => n + 1);
  }

  useEffect(() => {
    let current = true;
    discoverEdges(vaultId).then(result => {
      if (current) setEntries(result);
    }).catch(err => {
      if (current) setError(err instanceof Error ? err.message : 'Discovery failed');
    }).finally(() => {
      if (current) setLoading(false);
    });
    return () => { current = false; };
  }, [vaultId, generation]);

  return { entries, error, loading, refresh };
}
