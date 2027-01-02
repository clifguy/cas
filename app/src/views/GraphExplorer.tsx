import { EdgeRefresh } from '../components/EdgeRefresh';
import { edgeHint, useEdgeVocabulary } from '../useEdgeVocabulary';
import { useEffect, useRef, useState, useCallback, useMemo } from 'react';
import { useParams, useNavigate, useOutletContext } from 'react-router';
import { Network } from 'vis-network';
import { DataSet } from 'vis-data';
import type { VaultContext } from '../App';
import type { DocumentSummary, TraversalNode, ResolutionPathEntry } from '../api/types';
import { AdditionalRelationships } from '../components/AdditionalRelationships';
import { relationships, type AdditionalCount } from '../api/relationships';
import { getDocument as fetchDocument } from '../api/documents';
import { pickEdgeEndpoint } from '../utils/graph';

// Shape mapping for doc_type
const docTypeShapes: Record<string, string> = {
  design_spec: 'diamond',
  technical_disclosure: 'box',
  reference: 'ellipse',
  status_report: 'triangle',
  meeting_notes: 'star',
  note: 'dot',
  article: 'square',
  bookmark: 'triangleDown',
};

// Edge dash patterns by type. retracts and merged_from are CAS-ADR-017
// meta-edges: shown but visually distinct from semantic relationships.
const edgeStyles: Record<string, { dashes: boolean | number[]; color: string }> = {
  supersedes: { dashes: false, color: '#c62828' },
  derived_from: { dashes: [10, 5], color: '#1565c0' },
  instantiated_from: { dashes: [12, 3, 3, 3], color: '#0277bd' },
  covers: { dashes: [5, 5], color: '#2e7d32' },
  bundles_with: { dashes: [2, 4], color: '#f57f17' },
  references: { dashes: [8, 3, 2, 3], color: '#6a1b9a' },
  authoritative_for: { dashes: false, color: '#00695c' },
  depends_on: { dashes: [15, 5], color: '#e65100' },
  sync_target: { dashes: [4, 4], color: '#37474f' },
  retracts: { dashes: [3, 3], color: '#b71c1c' },
  merged_from: { dashes: [12, 6], color: '#4527a0' },
};

function styleFor(name: string) {
  return Object.hasOwn(edgeStyles, name) ? edgeStyles[name] : { dashes: false, color: '#666' };
}

const lifecycleOpacity: Record<string, number> = {
  active: 1.0,
  draft: 0.8,
  archived: 0.3,
};

export default function GraphExplorer() {
  const { vaultId } = useOutletContext<VaultContext>();
  const { id } = useParams<{ id: string }>();
  return <GraphExplorerContent key={JSON.stringify([vaultId, id])} />;
}

function GraphExplorerContent() {
  const { id } = useParams<{ id: string }>();
  const { vaultId, vault } = useOutletContext<VaultContext>();
  const navigate = useNavigate();
  const containerRef = useRef<HTMLDivElement>(null);
  const networkRef = useRef<Network | null>(null);

  const [depth, setDepth] = useState(2);
  const [layout, setLayout] = useState<'hierarchical' | 'force'>('hierarchical');
  const vocabulary = useEdgeVocabulary(vaultId);
  const [hiddenTypes, setHiddenTypes] = useState(new Set<string>());
  const [lifecycleFilterOverrides, setLifecycleFilterOverrides] =
    useState<Record<string, boolean> | null>(null);
  // Default every lifecycle state to visible once the vault is known; a user
  // toggle is captured as an explicit override map. Deriving the effective
  // filter set during render avoids a setState-in-effect sync — the useState
  // initializer can't see the vault, which arrives via outlet context.
  const lifecycleFilters = useMemo<Record<string, boolean>>(() => {
    if (lifecycleFilterOverrides) return lifecycleFilterOverrides;
    const filters: Record<string, boolean> = {};
    if (vault) for (const s of vault.lifecycle_states ?? []) filters[s.value] = true;
    return filters;
  }, [lifecycleFilterOverrides, vault]);
  const [selectedNode, setSelectedNode] = useState<DocumentSummary | null>(null);
  const [centerNodeId, setCenterNodeId] = useState(id);
  const [traversalData, setTraversalData] = useState<TraversalNode[]>([]);
  const [centerDoc, setCenterDoc] = useState<DocumentSummary | null>(null);
  const [counts, setCounts] = useState<AdditionalCount[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  // Chain-scoped resolution debug trace (CAS-ADR-017). Off by default.
  const [debugMode, setDebugMode] = useState(false);
  const [resolutionPath, setResolutionPath] = useState<ResolutionPathEntry[]>([]);

  // Fetch traversal data from API
  useEffect(() => {
    let current = true;
    async function load() {
      if (!centerNodeId) return;
      setLoading(true);
      setError('');
      try {
        const [resp, doc] = await Promise.all([
          relationships(vaultId, { start_id: centerNodeId, direction: 'both', depth, debug: debugMode }),
          fetchDocument(vaultId, centerNodeId),
        ]);
        if (!current) return;
        setTraversalData(resp.nodes);
        setCounts(resp.counts);
        setResolutionPath(resp.resolution_path ?? []);
        setCenterDoc({
          id: doc.id,
          title: doc.title,
          lifecycle_status: doc.lifecycle_status,
          source_type: doc.source_type,
          source_path: doc.source_path,
          version_label: doc.version_label,
          project: doc.project,
          doc_type: doc.doc_type,
          tags: doc.tags,
          document_date: doc.document_date,
          source_modified_at: doc.source_modified_at,
          semantic_abstract: doc.semantic_abstract,
          tier3_metadata: doc.tier3_metadata,
          relocated_from: doc.relocated_from,
          relocated_to: doc.relocated_to,
        });
        setLoading(false);
      } catch (err) {
        if (!current) return;
        setError(err instanceof Error ? err.message : 'Failed to load graph');
        setTraversalData([]);
        setResolutionPath([]);
        setLoading(false);
      }
    }
    load();
    return () => { current = false; };
  }, [vaultId, centerNodeId, depth, debugMode]);

  // Share one filtered population between the canvas and the readable list.
  const { nodeMap, documents, anchors, visEdgeData, pairs } = useMemo(() => {
    const nodeMap = new Map<string, DocumentSummary>();
    if (centerDoc && lifecycleFilters[centerDoc.lifecycle_status]) {
      nodeMap.set(centerDoc.id, centerDoc);
    }

    const filteredEdges = traversalData.filter(n => {
      if (hiddenTypes.has(n.edge.edge_type)) return false;
      if (!lifecycleFilters[n.document.lifecycle_status]) return false;
      return true;
    });

    for (const n of filteredEdges) {
      nodeMap.set(n.document.id, n.document);
    }

    // A chain-scoped walk can return an edge anchored on a version
    // outside the visible documents. Keep that literal endpoint distinct
    // from the center and respect lifecycle filters on known documents.
    const known = new Map(traversalData.map(n => [n.document.id, n.document]));
    if (centerDoc) known.set(centerDoc.id, centerDoc);
    const anchors = new Set<string>();
    for (const { edge } of filteredEdges) {
      if (edge.target_id == null) continue;
      for (const endpoint of [edge.source_id, edge.target_id]) {
        const doc = known.get(endpoint);
        if (!doc) anchors.add(endpoint);
        else if (lifecycleFilters[doc.lifecycle_status]) nodeMap.set(endpoint, doc);
      }
    }
    const documents = Array.from(nodeMap.values()).map(doc => {
      const versionSuffix = doc.version_label ? ` (${doc.version_label})` : '';
      const fullLabel = doc.title + versionSuffix;
      return {
        id: doc.id,
        label: fullLabel.length > 30 ? fullLabel.slice(0, 27) + '...' : fullLabel,
        shape: docTypeShapes[doc.doc_type ?? ''] ?? 'dot',
        opacity: lifecycleOpacity[doc.lifecycle_status] ?? 1.0,
        color: doc.id === centerNodeId ? '#ff8f00' : '#607d8b',
        font: { size: 12, color: '#333' },
        title: `${doc.title}${versionSuffix}\nType: ${doc.doc_type ?? 'unset'}\nStatus: ${doc.lifecycle_status}`,
        borderWidth: doc.id === centerNodeId ? 3 : 1,
      };
    });
    const visible = (id: string) => nodeMap.has(id) || anchors.has(id);

    // Deduplicate edges and filter to edges where both endpoints are in nodeMap.
    // `retracts` edges have null target_id (target is an edge, not a doc); they
    // are dropped from the graph view since vis-network needs document endpoints.
    const seenEdges = new Set<string>();
    const visEdgeData = filteredEdges
      .filter(n => {
        if (seenEdges.has(n.edge.id)) return false;
        seenEdges.add(n.edge.id);
        if (n.edge.target_id == null) return false;
        return visible(n.edge.source_id) && visible(n.edge.target_id);
      })
      .map(n => {
        const style = styleFor(n.edge.edge_type);
        const tombstoned = n.edge.valid_until_version != null;
        return {
          id: n.edge.id,
          from: n.edge.source_id,
          // target_id is non-null here (filtered above) but TS narrowing
          // doesn't carry through .filter; cast for the network payload.
          to: n.edge.target_id as string,
          dashes: tombstoned ? [1, 4] as number[] : style.dashes,
          color: { color: style.color, opacity: tombstoned ? 0.35 : 1 },
          arrows: 'to',
          name: n.edge.edge_type + (tombstoned ? ' (tombstoned)' : ''),
          label: n.edge.edge_type.replace(/_/g, ' ') + (tombstoned ? ' (tombstoned)' : ''),
          font: { size: 9, color: tombstoned ? '#bbb' : '#999', strokeWidth: 0 },
        };
      });

    // Distribute edges around a canonical endpoint order. Reversing an
    // arrow also reverses which side a clockwise curve occupies.
    const pairs = new Map<string, typeof visEdgeData>();
    for (const edge of visEdgeData) {
      const key = JSON.stringify([edge.from, edge.to].sort());
      if (!pairs.has(key)) pairs.set(key, []);
      pairs.get(key)!.push(edge);
    }
    return { nodeMap, documents, anchors, visEdgeData, pairs };
  }, [traversalData, centerDoc, centerNodeId, hiddenTypes, lifecycleFilters]);

  const parallel = Array.from(pairs.values()).filter(group => group.length > 1).flat();
  function endpoint(id: string) {
    const doc = nodeMap.get(id);
    return doc ? `${doc.title} (${id})` : `Version ${id}`;
  }

  const renderGraph = useCallback(() => {
    if (!containerRef.current || loading) return;
    const visNodes = new DataSet([
      ...documents,
      ...Array.from(anchors, id => ({ id, label: 'Version ' + id, shape: 'box', color: '#eee' })),
    ]);
    const visEdges = new DataSet(Array.from(pairs.values()).flatMap(group =>
      group.map((edge, index) => {
        if (group.length === 1) return edge;
        // Layout, zoom and arbitrary name lengths defeat fixed label offsets.
        // Keep every arrow interactive and put its full name in normal flow.
        const title = document.createElement('span');
        title.textContent = edge.name;
        const arrow = { ...edge, label: '', title };
        if (edge.from === edge.to) {
          return { ...arrow, selfReference: { size: 35, angle: 2 * Math.PI * index / group.length } };
        }
        const offset = (2 * index - group.length + 1) / (group.length - 1);
        const clockwise = (offset > 0) === (edge.from < edge.to);
        return {
          ...arrow,
          smooth: {
            enabled: offset !== 0,
            type: clockwise ? 'curvedCW' : 'curvedCCW',
            roundness: Math.abs(offset) * 0.65,
          },
        };
      }),
    ));

    const options: Record<string, unknown> = {
      interaction: { hover: true, tooltipDelay: 200 },
      physics: layout === 'force'
        ? { enabled: true, solver: 'forceAtlas2Based' }
        : { enabled: false },
      layout: layout === 'hierarchical'
        ? { hierarchical: { direction: 'UD', sortMethod: 'directed', levelSeparation: 120, nodeSpacing: 150 } }
        : {},
      nodes: { borderWidth: 1, borderWidthSelected: 3 },
      edges: { smooth: { type: 'cubicBezier' } },
    };

    const network = new Network(containerRef.current, { nodes: visNodes, edges: visEdges }, options);
    networkRef.current = network;

    network.on('click', (params: { nodes: string[]; edges: string[] }) => {
      if (params.nodes.length > 0) {
        const clickedId = params.nodes[0];
        const doc = nodeMap.get(clickedId) ?? null;
        setSelectedNode(doc);
        return;
      }
      if (params.edges.length > 0) {
        const edgeId = params.edges[0];
        const edgeInfo = visEdgeData.find(e => e.id === edgeId);
        if (edgeInfo) {
          const nextCenter = pickEdgeEndpoint({ from: edgeInfo.from, to: edgeInfo.to }, centerNodeId);
          if (nextCenter !== centerNodeId) {
            setSelectedNode(null);
            setCenterNodeId(nextCenter);
          }
        }
        return;
      }
      setSelectedNode(null);
    });

    network.on('doubleClick', (params: { nodes: string[] }) => {
      if (params.nodes.length > 0) {
        navigate(`/documents/${params.nodes[0]}`);
      }
    });

    return () => network.destroy();
  }, [nodeMap, documents, anchors, visEdgeData, pairs, centerNodeId, layout, navigate, loading]);

  useEffect(() => {
    const cleanup = renderGraph();
    return () => cleanup?.();
  }, [renderGraph]);

  const names = new Set(vocabulary.entries.keys());
  for (const node of traversalData) names.add(node.edge.edge_type);
  for (const row of counts) names.add(row.type);

  if (!vault) return <div>Vault not found.</div>;
  if (loading) return <div>Loading graph...</div>;
  if (error) return <div style={{ color: '#c62828' }}>Error: {error}</div>;

  return (
    <div>
      <div style={{ marginBottom: 8 }}>
        <a href="#" onClick={e => { e.preventDefault(); navigate(`/documents/${id}`); }} style={{ fontSize: 12, color: '#666' }}>
          &larr; Back to document
        </a>
      </div>

      <h1 style={{ margin: '0 0 16px', fontSize: 18 }}>Graph Explorer</h1>

      <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', marginBottom: 16, padding: 12, background: '#f9f9f9', border: '1px solid #eee', borderRadius: 4 }}>
        <div>
          <label style={controlLabelStyle}>Depth: {depth}</label>
          <input type="range" min={1} max={5} value={depth} onChange={e => setDepth(Number(e.target.value))} style={{ width: 100 }} />
        </div>

        <div>
          <label style={controlLabelStyle}>Layout</label>
          <select value={layout} onChange={e => setLayout(e.target.value as 'hierarchical' | 'force')} style={{ padding: '2px 6px', fontSize: 12 }}>
            <option value="hierarchical">Hierarchical</option>
            <option value="force">Force-directed</option>
          </select>
        </div>

        <div>
          <label style={controlLabelStyle}>Edge types</label>
          <EdgeRefresh vocabulary={vocabulary} onRefresh={() => setHiddenTypes(new Set())} />
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
            {Array.from(names, et => (
              <label key={et} style={{ fontSize: 11, display: 'flex', alignItems: 'center', gap: 2 }}>
                <input type="checkbox" checked={!hiddenTypes.has(et)} onChange={e => {
                  const next = new Set(hiddenTypes);
                  if (e.target.checked) next.delete(et);
                  else next.add(et);
                  setHiddenTypes(next);
                }} />
                <span style={{ color: styleFor(et).color }}>{et} · {edgeHint(vocabulary.entries.get(et))}</span>
              </label>
            ))}
          </div>
        </div>

        <div>
          <label style={controlLabelStyle}>Lifecycle</label>
          <div style={{ display: 'flex', gap: 6 }}>
            {(vault.lifecycle_states ?? []).map(ls => (
              <label key={ls.value} style={{ fontSize: 11, display: 'flex', alignItems: 'center', gap: 2 }}>
                <input type="checkbox" checked={lifecycleFilters[ls.value]} onChange={e => setLifecycleFilterOverrides({ ...lifecycleFilters, [ls.value]: e.target.checked })} />
                {ls.label}
              </label>
            ))}
          </div>
        </div>

        <div>
          <label style={controlLabelStyle}>Resolution debug</label>
          <label style={{ fontSize: 11, display: 'flex', alignItems: 'center', gap: 4 }}>
            <input
              type="checkbox"
              checked={debugMode}
              onChange={e => setDebugMode(e.target.checked)}
            />
            <span title="When on, traverse returns a resolution_path trace of anchor checks, retracts, and tombstones (CAS-ADR-017).">
              Debug chain resolution
            </span>
          </label>
        </div>

        <div>
          <label style={controlLabelStyle}>&nbsp;</label>
          <button
            onClick={() => { if (selectedNode) setCenterNodeId(selectedNode.id); }}
            disabled={!selectedNode}
            style={{ padding: '3px 10px', fontSize: 12, border: '1px solid #ccc', borderRadius: 3, cursor: 'pointer' }}
          >
            Re-center
          </button>
        </div>
      </div>

      {parallel.length > 0 && (
        <div style={{ fontSize: 12, marginBlock: 8, overflowWrap: 'anywhere' }}>
          Parallel relationships
          <ul aria-label="Parallel relationships">
            {parallel.map(edge => (
              <li key={edge.id}>{endpoint(edge.from)} → <strong>{edge.name}</strong> → {endpoint(edge.to)}</li>
            ))}
          </ul>
        </div>
      )}
      <AdditionalRelationships counts={counts.filter(row =>
        !hiddenTypes.has(row.type) && lifecycleFilters[row.document.lifecycle_status],
      )} />
      <div style={{ display: 'flex', gap: 16 }}>
        <div ref={containerRef} style={{ flex: 1, height: 500, border: '1px solid #ddd', borderRadius: 4, background: '#fff' }} />

        {selectedNode && (
          <div style={{ width: 220, border: '1px solid #ddd', borderRadius: 4, padding: 12, flexShrink: 0 }}>
            <h3 style={{ margin: '0 0 8px', fontSize: 14 }}>{selectedNode.title}</h3>
            <div style={{ fontSize: 12, color: '#666', marginBottom: 4 }}><strong>Type:</strong> {selectedNode.doc_type ?? 'unset'}</div>
            <div style={{ fontSize: 12, color: '#666', marginBottom: 12 }}><strong>Status:</strong> {selectedNode.lifecycle_status}</div>
            <a href="#" onClick={e => { e.preventDefault(); navigate(`/documents/${selectedNode.id}`); }} style={{ fontSize: 12, color: '#1565c0' }}>
              Open Document Detail
            </a>
          </div>
        )}
      </div>

      <div style={{ marginTop: 16, padding: 12, background: '#f9f9f9', border: '1px solid #eee', borderRadius: 4 }}>
        <div style={{ fontSize: 11, color: '#666', marginBottom: 4, fontWeight: 600 }}>Legend</div>
        <div style={{ display: 'flex', gap: 24, flexWrap: 'wrap', fontSize: 11, color: '#888' }}>
          <span>Node shape = doc type</span>
          <span>Node opacity = lifecycle state</span>
          <span>Orange border = center node</span>
          <span>Edge color/dash = edge type</span>
          <span>Faded edge with dotted pattern = tombstoned (merged_from terminated)</span>
          <span>Click edge = re-center on other endpoint</span>
          <span>Double-click = open document</span>
        </div>
        <div style={{ fontSize: 11, color: '#888', marginTop: 4 }}>
          Note: <code>retracts</code> edges target an edge instance (not a document)
          and are not rendered in the graph view; use the Document Detail edge
          list to inspect them.
        </div>
      </div>

      {debugMode && (
        <div style={{ marginTop: 16, padding: 12, background: '#fffde7', border: '1px solid #ffe082', borderRadius: 4 }}>
          <div style={{ fontSize: 12, color: '#5d4037', marginBottom: 6, fontWeight: 600 }}>
            Resolution path ({resolutionPath.length} {resolutionPath.length === 1 ? 'event' : 'events'})
          </div>
          {resolutionPath.length === 0 ? (
            <div style={{ fontSize: 11, color: '#888' }}>
              No chain-scoped resolution events for this traversal.
            </div>
          ) : (
            <div style={{ maxHeight: 180, overflowY: 'auto' }}>
              <table style={{ borderCollapse: 'collapse', fontSize: 11, fontFamily: 'ui-monospace, monospace' }}>
                <thead>
                  <tr style={{ color: '#666', textAlign: 'left' }}>
                    <th style={resCellStyle}>event</th>
                    <th style={resCellStyle}>edge_id</th>
                    <th style={resCellStyle}>anchor_field</th>
                    <th style={resCellStyle}>anchor_version</th>
                    <th style={resCellStyle}>retracted_edge_id</th>
                    <th style={resCellStyle}>tombstone_version</th>
                  </tr>
                </thead>
                <tbody>
                  {resolutionPath.map((entry, i) => (
                    <tr key={i} style={{ color: resEventColor(entry.event_type) }}>
                      <td style={resCellStyle}>{entry.event_type}</td>
                      <td style={resCellStyle}>{entry.edge_id}</td>
                      <td style={resCellStyle}>{entry.anchor_field ?? ''}</td>
                      <td style={resCellStyle}>{entry.anchor_version ?? ''}</td>
                      <td style={resCellStyle}>{entry.retracted_edge_id ?? ''}</td>
                      <td style={resCellStyle}>{entry.tombstone_version ?? ''}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const controlLabelStyle: React.CSSProperties = {
  display: 'block',
  fontSize: 10,
  color: '#666',
  marginBottom: 3,
  fontWeight: 600,
  textTransform: 'uppercase',
};

const resCellStyle: React.CSSProperties = {
  padding: '2px 8px',
  borderBottom: '1px solid #f0e9d2',
  whiteSpace: 'nowrap',
};

function resEventColor(event: ResolutionPathEntry['event_type']): string {
  switch (event) {
    case 'anchor_hit':
      return '#2e7d32';
    case 'anchor_miss':
      return '#c62828';
    case 'retracts_applied':
      return '#b71c1c';
    case 'tombstone_applied':
      return '#6d4c41';
  }
}
