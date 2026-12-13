import type { useEdgeVocabulary } from '../useEdgeVocabulary';

export function EdgeRefresh({ vocabulary, onRefresh }: {
  vocabulary: ReturnType<typeof useEdgeVocabulary>;
  onRefresh?: () => void;
}) {
  return (
    <div style={{ fontSize: 12, marginBlock: 6 }}>
      <button type="button" disabled={vocabulary.loading} onClick={() => {
        onRefresh?.();
        vocabulary.refresh();
      }}>Refresh edge types</button>
      {vocabulary.loading && ' Loading edge types…'}
      {vocabulary.error && <span role="alert"> Cannot load edge types: {vocabulary.error}</span>}
      {!vocabulary.loading && !vocabulary.error && !vocabulary.entries.size && ' No edge types available.'}
    </div>
  );
}
