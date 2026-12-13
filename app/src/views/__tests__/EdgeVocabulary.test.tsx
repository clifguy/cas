import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import DocumentDetail from '../DocumentDetail';
import GraphExplorer from '../GraphExplorer';
import { EdgeReview } from '../Review';

let drawn: string[];
vi.mock('vis-network', () => ({
  Network: class {
    constructor(_: unknown, data: { edges: { getIds(): string[] } }) {
      drawn = data.edges.getIds();
    }
    on() {}
    destroy() {}
  },
}));

const definition = {
  edge_type: 'pays', origin: 'auxiliary', description: 'Purchase pays invoice',
  writable: true, resolution_policy: 'none',
};
const retired = { ...definition, edge_type: 'old', description: 'Old relation', writable: false };
const doc = { id: 'a', title: 'Purchase', lifecycle_status: 'active', tags: [], pipeline_status: 'ready' };
function candidate(edge_type: string) {
  return {
    edge_type, id: edge_type, source_id: 'a', target_id: 'b',
    confidence_tier: 2, created_at: '', inference_evidence: 'Matched',
  };
}

function server(entries: unknown[]) {
  const discover = vi.fn<(path: string) => Promise<Response>>(() => Promise.resolve(Response.json({ entries })));
  const writes = vi.fn<(path: string, body: unknown) => Response>(() => Response.json({}));
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/edge-types')) return discover(path);
    if (path.endsWith('/documents/a')) return Response.json(doc);
    if (path.endsWith('/traverse')) return Response.json({
      nodes: ['pays', 'historical'].map(name => ({
        edge: { ...candidate(name), resolution_policy: name === 'pays' ? 'none' : undefined }, document: { ...doc, id: 'b' },
      })),
    });
    return writes(path, JSON.parse(String(init?.body)));
  });
  return { discover, writes };
}
afterEach(() => vi.unstubAllGlobals());

function view(vaultId = 'one', graph = false) {
  const vault = { lifecycle_states: [{ value: 'active', label: 'Active' }] };
  return (
    <MemoryRouter initialEntries={['/a']}>
      <Routes>
        <Route element={<Outlet context={{ vaultId, vault }} />}>
          <Route path=":id" element={graph ? <GraphExplorer /> : <DocumentDetail />} />
        </Route>
      </Routes>
    </MemoryRouter>
  );
}

async function open() {
  fireEvent.click(await screen.findByText('Add Edge'));
  return screen.findByRole('combobox', { name: 'Edge type' });
}
function change(field: HTMLElement, value: string) {
  fireEvent.change(field, { target: { value } });
}
function refresh() {
  fireEvent.click(screen.getByText('Refresh edge types'));
}

it.each(['none', 'transitive_source', 'transitive_target', 'transitive_both', 'retracts'])(
  'sends only the selected anchors for %s', async policy => {
    const retract = policy === 'retracts';
    const entry = retract
      ? { ...definition, edge_type: 'retracts', origin: 'standard', resolution_policy: 'none' }
      : { ...definition, resolution_policy: policy };
    const { writes } = server([entry, retired, { ...definition, edge_type: 'unknown', resolution_policy: null }]);
    writes.mockReturnValue(Response.json({ results: [{
      status: 'success', edge: { ...candidate(entry.edge_type), id: 'created', notes: 'Created here' },
    }] }));
    render(view());
    const select = await open();
    expect(select).toHaveValue('');
    expect(screen.getByText('Create')).toBeDisabled();
    expect(screen.getByRole('option', { name: /old/ })).toBeDisabled();
    expect(screen.getByRole('option', { name: /unknown/ })).toBeDisabled();
    change(select, entry.edge_type);
    change(screen.getByPlaceholderText(retract ? 'Edge id to retract' : 'Enter document ID'), 'b');
    if (policy === 'transitive_both' || policy === 'transitive_target') {
      change(screen.getByPlaceholderText('document_id on target chain'), 'b1');
    }
    fireEvent.click(screen.getByText('Create'));
    expect(writes).toHaveBeenCalledExactlyOnceWith('/sage_vaults/one/edges', { items: [{
      edge_type: entry.edge_type, source_id: 'a',
      ...(retract ? { retracted_edge_id: 'b' } : { target_id: 'b' }),
      ...(['transitive_source', 'transitive_both', 'retracts'].includes(policy) && { source_valid_from_version: 'a' }),
      ...(['transitive_target', 'transitive_both'].includes(policy) && { target_valid_from_version: 'b1' }),
    }] });
    await screen.findByText(/Created here/);
    expect(screen.queryByText('Create')).toBeNull();
  },
);

it('keeps the draft through discovery failure, policy change and server retirement', async () => {
  const { discover, writes } = server([definition]);
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'invoice');
  discover.mockRejectedValueOnce(new Error('offline'));
  refresh();
  await screen.findByText(/offline/);
  expect(screen.getByText('Create')).toBeDisabled();
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, resolution_policy: 'transitive_target' }] }));
  refresh();
  await screen.findByRole('option', { name: /pays/ });
  change(screen.getByRole('combobox'), 'pays');
  change(screen.getByPlaceholderText('document_id on target chain'), 'invoice');
  discover.mockResolvedValue(Response.json({ entries: [] }));
  writes.mockReturnValue(Response.json({ results: [{ status: 'error', error: { error: 'retired', message: 'No longer allowed' } }] }));
  fireEvent.click(screen.getByText('Create'));
  await screen.findByText(/No longer allowed/);
  expect(screen.getByPlaceholderText('Enter document ID')).toHaveValue('invoice');
  expect(screen.getByText('Create')).toBeDisabled();
  expect(writes).toHaveBeenCalledTimes(1);
});

it('filters actual graph edges, including historical names, and resets on refresh', async () => {
  const { discover } = server([definition, retired]);
  render(view('one', true));
  const toggle = await screen.findByRole('checkbox', { name: /Purchase pays invoice/ });
  expect(drawn).toEqual(['pays', 'historical']);
  fireEvent.click(toggle);
  expect(drawn).toEqual(['historical']);
  discover.mockResolvedValueOnce(Response.json({ entries: [definition] }));
  refresh();
  await waitFor(() => expect(screen.queryByText(/old/)).toBeNull());
  expect(drawn).toEqual(['pays', 'historical']);
});

it('ignores a late reply when a second vault uses another policy and roster', async () => {
  const { discover } = server([{ ...definition, resolution_policy: 'transitive_source' }]);
  let finish!: (response: Response) => void;
  discover.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  const { rerender } = render(view());
  await screen.findByText('Add Edge');
  rerender(view('two'));
  const select = await open();
  await act(async () => finish(Response.json({ entries: [retired, definition] })));
  expect(discover).toHaveBeenLastCalledWith('/sage_vaults/two/edge-types');
  expect(screen.queryByRole('option', { name: /old/ })).toBeNull();
  change(select, 'pays');
  expect(screen.getByText(/Source anchor/)).toBeInTheDocument();
});

it.each(['single', 'group', 'all'])('limits %s confirmation to writable candidates', async mode => {
  const { writes } = server([definition, retired]);
  render(<MemoryRouter><EdgeReview vaultId="one" edges={['pays', 'old', 'constructor'].map(candidate)} /></MemoryRouter>);
  await screen.findByText(/Purchase pays invoice/);
  expect(screen.getAllByText('Confirm')[1]).toBeDisabled();
  expect(screen.getAllByText('Confirm')[2]).toBeDisabled();
  fireEvent.click(mode === 'single' ? screen.getAllByText('Confirm')[0] : screen.getAllByText('Confirm All')[mode === 'group' ? 1 : 0]);
  await waitFor(() => expect(screen.getAllByText('Confirm')).toHaveLength(2));
  expect(writes).toHaveBeenCalledExactlyOnceWith('/sage_vaults/one/staging-edges/pays/confirm', {});
});

it('shows a rejected staged candidate, refreshes its availability and still allows dismissal', async () => {
  const { writes, discover } = server([definition]);
  render(<MemoryRouter><EdgeReview vaultId="one" edges={[candidate('pays')]} /></MemoryRouter>);
  await screen.findByText(/Purchase pays invoice/);
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, writable: false }] }));
  writes.mockReturnValueOnce(Response.json({
    code: 'invalid_parameter', message: 'Invalid edge_id', detail: { constraint: 'Type retired' },
  }, { status: 422 }));
  fireEvent.click(screen.getByText('Confirm'));
  await screen.findByText(/Type retired/);
  await screen.findByText(/unavailable for creation/);
  expect(screen.getByText('Confirm')).toBeDisabled();
  fireEvent.click(screen.getByText('Dismiss'));
  await screen.findByText('No edges pending review.');
  expect(writes).toHaveBeenLastCalledWith('/sage_vaults/one/staging-edges/pays/dismiss', {});
});

it('displays stored policy separately from the definition for future writes', async () => {
  server([{ ...definition, resolution_policy: 'transitive_both' }]);
  render(view());
  await screen.findByText(/Stored policy: none/);
  expect(screen.getByText('historical')).toBeInTheDocument();
});

it('never exposes another vault’s open draft or choices while discovery is pending', async () => {
  const { discover, writes } = server([definition]);
  const { rerender } = render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'private-invoice');
  discover.mockReturnValueOnce(new Promise<Response>(() => {}));
  rerender(view('two'));
  await waitFor(() => expect(discover).toHaveBeenCalledWith('/sage_vaults/two/edge-types'));
  await screen.findByText('Add Edge');
  expect(screen.queryByDisplayValue('private-invoice')).toBeNull();
  const select = await open();
  expect(select).toBeDisabled();
  expect(screen.queryByRole('option', { name: /pays/ })).toBeNull();
  expect(writes).not.toHaveBeenCalled();
});
