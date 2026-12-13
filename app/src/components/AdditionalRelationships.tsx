import type { AdditionalCount } from '../api/relationships';

export function AdditionalRelationships({ counts }: { counts: AdditionalCount[] }) {
  if (!counts.length) return null;
  return (
    <div style={{ fontSize: 12, marginBlock: 8 }}>
      Additional relationships (individual details unavailable)
      <ul>
        {counts.map(({ document, type, count }) => (
          <li key={JSON.stringify([document.id, type])}>
            {document.title || document.id} · {type} × {count}
          </li>
        ))}
      </ul>
    </div>
  );
}
