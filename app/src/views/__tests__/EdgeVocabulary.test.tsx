import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import DocumentDetail from '../DocumentDetail';
import GraphExplorer from '../GraphExplorer';
import Review, { EdgeReview } from '../Review';

let drawn: string[];
let arrows: { from: string; to: string }[];
vi.mock('vis-network', () => ({
  Network: class {
    constructor(_: unknown, data: { edges: { getIds(): string[]; get(): typeof arrows } }) {
      arrows = data.edges.get();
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

function neighbor(name: string, id: string, source = 'a', target = id) {
  return {
    edge: { ...candidate(name), source_id: source, target_id: target, resolution_policy: 'none' },
    document: { ...doc, id, title: 'Neighbor ' + id }, depth: 1, edge_counts: { [name]: 1 },
  };
}

function server(entries: unknown[]) {
  const traverse = vi.fn<(type?: string) => unknown>(() => ({
    nodes: [neighbor('pays', 'b'), neighbor('historical', 'c')],
  }));
  const discover = vi.fn<(path: string) => Promise<Response>>(() => Promise.resolve(Response.json({ entries })));
  const writes = vi.fn<(path: string, body: unknown) => Response>(() => Response.json({}));
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/edge-types')) return discover(path);
    if (path.endsWith('/documents/a')) return Response.json(doc);
    if (path.endsWith('/traverse')) return Response.json(traverse(JSON.parse(String(init?.body)).edge_type));
    if (path.includes('/pending-metadata?')) return Response.json({ items: [], total_available: 0 });
    if (path.endsWith('/staging-edges')) return Response.json({
      items: [{ ...candidate('pays'), source_id: path.split('/')[2] }],
    });
    return writes(path, JSON.parse(String(init?.body)));
  });
  return { discover, writes, traverse };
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
      status: 'success', created: true, edge: { ...candidate(entry.edge_type), id: 'created', notes: 'Created here' },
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
    expect(screen.getAllByText(/Stored policy: none/)).toHaveLength(2);
    expect(screen.queryByText('Create')).toBeNull();
  },
);

it('keeps the draft through discovery failure, policy change and server retirement', async () => {
  const { discover, writes } = server([definition]);
  render(view());
  change(await open(), 'pays');
  expect(screen.getByText('Create')).toBeEnabled();
  change(screen.getByPlaceholderText('Enter document ID'), 'invoice');
  discover.mockRejectedValueOnce(new Error('offline'));
  refresh();
  await screen.findByText(/offline/);
  expect(screen.getByText('Create')).toBeDisabled();
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, resolution_policy: 'transitive_target' }] }));
  refresh();
  await screen.findByRole('option', { name: /pays/ });
  expect(screen.getByRole('combobox')).toHaveValue('');
  expect(screen.getByText('Create')).toBeDisabled();
  change(screen.getByRole('combobox'), 'pays');
  change(screen.getByPlaceholderText('document_id on target chain'), 'invoice');
  discover.mockResolvedValue(Response.json({ entries: [] }));
  writes.mockReturnValue(Response.json({ results: [{ status: 'error', error: { error: 'retired', message: 'No longer allowed' } }] }));
  fireEvent.click(screen.getByText('Create'));
  await screen.findByText(/No longer allowed/);
  await screen.findByText(/No edge types available/);
  expect(screen.queryByRole('option', { name: /pays/ })).toBeNull();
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
  expect(screen.getByRole('checkbox', { name: /Old relation/ })).toBeChecked();
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, description: 'Updated relation' }] }));
  refresh();
  expect(await screen.findByRole('checkbox', { name: /Updated relation/ })).toBeChecked();
  expect(screen.queryByRole('checkbox', { name: /Old relation/ })).toBeNull();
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
  const { writes } = server([definition, retired, { ...definition, edge_type: 'references', origin: 'standard', description: 'Source refers to target.' }]);
  const rows = ['pays', 'pays', 'references', 'old', 'constructor'].map((name, i) => ({
    ...candidate(name), id: 'row-' + i,
  }));
  render(<MemoryRouter><EdgeReview vaultId="one" edges={rows} /></MemoryRouter>);
  await screen.findByText('auxiliary · Purchase pays invoice');
  expect(screen.getByText('standard · Source refers to target.')).toBeInTheDocument();
  const groups = screen.getAllByText('Confirm All');
  expect(groups[3]).toBeDisabled();
  expect(groups[4]).toBeDisabled();
  expect(screen.getAllByText('Confirm')[3]).toBeDisabled();
  expect(screen.getAllByText('Confirm')[4]).toBeDisabled();
  fireEvent.click(mode === 'single' ? screen.getAllByText('Confirm')[0] : groups[mode === 'group' ? 1 : 0]);
  const ids = mode === 'single' ? [0] : mode === 'group' ? [0, 1] : [0, 1, 2];
  await waitFor(() => expect(screen.getAllByText('Confirm')).toHaveLength(5 - ids.length));
  expect(writes.mock.calls).toEqual(ids.map(id => ['/sage_vaults/one/staging-edges/row-' + id + '/confirm', {}]));
});

it('shows a rejected staged candidate, refreshes its availability and still allows dismissal', async () => {
  const { writes, discover } = server([definition]);
  render(<MemoryRouter><EdgeReview vaultId="one" edges={[candidate('pays')]} /></MemoryRouter>);
  await screen.findByText(/Purchase pays invoice/);
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, description: 'Former payment', writable: false }] }));
  writes.mockReturnValueOnce(Response.json({
    code: 'invalid_parameter', message: 'Invalid edge_id', detail: { constraint: 'Type retired' },
  }, { status: 422 }));
  fireEvent.click(screen.getByText('Confirm'));
  await screen.findByText(/Type retired/);
  await screen.findByText('auxiliary · Former payment · unavailable for creation');
  expect(screen.getByText('Confirm')).toBeDisabled();
  fireEvent.click(screen.getByText('Dismiss'));
  await screen.findByText('No edges pending review.');
  expect(writes).toHaveBeenLastCalledWith('/sage_vaults/one/staging-edges/pays/dismiss', {});
});

it('displays stored policy separately from the definition for future writes', async () => {
  server([{ ...definition, resolution_policy: 'transitive_both' }]);
  render(view());
  expect(await screen.findAllByText(/Stored policy: none/)).toHaveLength(2);
  expect(screen.getByText('auxiliary · Purchase pays invoice')).toBeInTheDocument();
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

it('resets a retained same-name choice on successful refresh', async () => {
  server([definition]);
  render(view());
  change(await open(), 'pays');
  expect(screen.getByText('Create')).toBeEnabled();
  refresh();
  await screen.findByRole('option', { name: /pays/ });
  expect(screen.getByRole('combobox')).toHaveValue('');
  expect(screen.getByText('Create')).toBeDisabled();
});

it('refuses conflicting declarations', async () => {
  const { writes } = server([definition, { ...definition, writable: false }]);
  render(view());
  await open();
  expect(await screen.findByRole('alert')).toHaveTextContent(/duplicate/);
  expect(screen.getByText('Create')).toBeDisabled();
  expect(writes).not.toHaveBeenCalled();
});

it('resets graph filters across vaults', async () => {
  server([definition]);
  const { rerender } = render(view('one', true));
  fireEvent.click(await screen.findByRole('checkbox', { name: /pays/ }));
  expect(drawn).toEqual(['historical']);
  rerender(view('two', true));
  expect(await screen.findByRole('checkbox', { name: /Purchase pays invoice/ })).toBeChecked();
  expect(drawn).toEqual(['pays', 'historical']);
});

it('keeps old staging rows out of a new vault while discovery is pending', async () => {
  const { discover, writes } = server([definition]);
  function queue(vaultId: string) {
    return (
      <MemoryRouter initialEntries={['/review?tab=edges']}>
        <Routes>
          <Route element={<Outlet context={{ vaultId, vault: {} }} />}>
            <Route path="review" element={<Review />} />
          </Route>
        </Routes>
      </MemoryRouter>
    );
  }
  const { rerender } = render(queue('one'));
  await screen.findByText('auxiliary · Purchase pays invoice');
  expect(screen.getByText('one')).toBeInTheDocument();
  discover.mockReturnValueOnce(new Promise<Response>(() => {}));
  rerender(queue('two'));
  expect(screen.queryByText('one')).toBeNull();
  await screen.findByText('two');
  expect(screen.getByText('Confirm')).toBeDisabled();
  expect(writes).not.toHaveBeenCalled();
});

it.each([false, true])('resolves a counted sibling to its own edge, graph=%s', async graph => {
  const { traverse } = server([definition]);
  const primary = neighbor('pays', 'b');
  traverse.mockImplementation(type => ({ nodes: type === 'historical'
    ? [neighbor('historical', 'b', 'b', 'a')]
    : [{ ...primary, edge_counts: { pays: 1, historical: 1 } }] }));
  render(view('one', graph));
  if (graph) {
    const toggle = await screen.findByRole('checkbox', { name: /historical/ });
    expect(toggle).toBeChecked();
    expect(arrows).toMatchObject([
      { from: 'a', to: 'b', label: '', smooth: { type: 'curvedCCW' }, title: { textContent: 'pays' } },
      { from: 'b', to: 'a', label: '', smooth: { type: 'curvedCCW' }, title: { textContent: 'historical' } },
    ]);
    fireEvent.click(screen.getByRole('checkbox', { name: /Purchase pays invoice/ }));
    expect(drawn).toEqual(['historical']);
    expect(arrows[0]).toMatchObject({ from: 'b', to: 'a' });
  } else {
    await screen.findByText('historical');
    expect(screen.getAllByText('Neighbor b')).toHaveLength(2);
  }
  expect(traverse).toHaveBeenCalledWith('historical');
});

it.each([false, true])('keeps the effective neighbor and literal endpoints, graph=%s', async graph => {
  const { traverse } = server([definition]);
  traverse.mockReturnValue({ nodes: [
    neighbor('pays', 'b', 'prior', 'b'), neighbor('historical', 'c', 'c', 'prior'),
  ] });
  render(view('one', graph));
  if (graph) {
    await screen.findByRole('checkbox', { name: /Purchase pays invoice/ });
    expect(drawn).toEqual(['pays', 'historical']);
    expect(arrows[0]).toMatchObject({ from: 'prior', to: 'b' });
    expect(arrows[1]).toMatchObject({ from: 'c', to: 'prior' });
  } else {
    const outgoing = await screen.findByText('Neighbor b');
    expect(outgoing.parentElement).toHaveTextContent(/to Neighbor b/);
    expect(screen.getByText('Neighbor c').parentElement).toHaveTextContent(/from Neighbor c/);
    expect(screen.getAllByText(/prior/)).toHaveLength(2);
  }
});

it.each([false, true])('keeps unresolved counts without inventing an edge, graph=%s', async graph => {
  const { traverse } = server([definition]);
  traverse.mockImplementation(type => {
    if (type) throw new Error('type no longer known');
    return { nodes: [{ ...neighbor('pays', 'b'), edge_counts: { pays: 2, missing: 1 } }] };
  });
  render(view('one', graph));
  await screen.findByText(/missing × 1/);
  expect(screen.getByText(/pays × 1/)).toBeInTheDocument();
  if (graph) {
    expect(drawn).toEqual(['pays']);
    fireEvent.click(screen.getByRole('checkbox', { name: /missing/ }));
    expect(screen.queryByText(/missing × 1/)).toBeNull();
  } else {
    expect(screen.getAllByText(/Stored policy/)).toHaveLength(1);
  }
});

it('keeps a visible inherited edge when its version link is hidden', async () => {
  const { traverse } = server([definition]);
  traverse.mockReturnValue({ nodes: [
    neighbor('pays', 'b', 'prior', 'b'), neighbor('supersedes', 'prior'),
  ] });
  render(view('one', true));
  fireEvent.click(await screen.findByRole('checkbox', { name: /supersedes/ }));
  expect(drawn).toEqual(['pays']);
});

it.each([true, false])('preserves a draft when Core returns an existing edge, loaded=%s', async loaded => {
  const { writes, traverse } = server([{ ...definition, resolution_policy: 'transitive_target' }]);
  const existing = neighbor('pays', 'b');
  traverse.mockReturnValue({ nodes: loaded ? [existing] : [] });
  writes.mockReturnValue(Response.json({ results: [{
    status: 'success', created: false, edge: { ...existing.edge, notes: 'Stored note' },
  }] }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  change(screen.getByPlaceholderText('document_id on target chain'), 'b1');
  change(screen.getByPlaceholderText('Brief description'), 'Draft note');
  change(screen.getByPlaceholderText('Why this edge exists'), 'Draft reason');
  fireEvent.click(screen.getByText('Create'));
  await screen.findByText(/already exists.*not saved/);
  expect(writes).toHaveBeenCalledExactlyOnceWith('/sage_vaults/one/edges', { items: [{
    source_id: 'a', target_id: 'b', edge_type: 'pays', target_valid_from_version: 'b1',
    notes: 'Draft note', rationale: 'Draft reason',
  }] });
  expect(screen.getAllByText(/Stored policy: none/)).toHaveLength(1);
  expect(screen.getByText(/Stored note/)).toBeInTheDocument();
  expect(screen.getByRole('combobox')).toHaveValue('pays');
  expect(screen.getByPlaceholderText('Enter document ID')).toHaveValue('b');
  expect(screen.getByPlaceholderText('document_id on target chain')).toHaveValue('b1');
  expect(screen.getByPlaceholderText('Brief description')).toHaveValue('Draft note');
  expect(screen.getByPlaceholderText('Why this edge exists')).toHaveValue('Draft reason');
});

it.each([
  { total: 2, created: false, remaining: 0 },
  { total: 3, created: false, remaining: 1 },
  { total: 2, created: true, remaining: 1 },
])('reconciles a counted match once, total=$total created=$created', async ({ total, created, remaining }) => {
  const { writes, traverse } = server([definition]);
  const prior = neighbor('pays', 'b', 'prior', 'b');
  const other = neighbor('pays', 'c');
  traverse.mockImplementation(type => {
    if (type) throw new Error('unavailable');
    return { nodes: [
      { ...prior, edge_counts: { pays: total, historical: 1 } },
      { ...other, edge: { ...other.edge, id: 'other' }, edge_counts: { pays: 2 } },
    ] };
  });
  writes.mockImplementation(() => Response.json({ results: [{
    status: 'success', created, edge: { ...candidate('pays'), id: 'current', notes: 'Current match' },
  }] }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  expect(screen.getByText('Neighbor b · pays × ' + (total - 1))).toBeInTheDocument();
  fireEvent.click(screen.getByText('Create'));
  await screen.findByText(/Current match/);
  if (!created) {
    await screen.findByText(/already exists/);
    fireEvent.click(screen.getByText('Create'));
    await screen.findByText(/already exists/);
  }
  expect(writes).toHaveBeenCalledTimes(created ? 1 : 2);
  expect(screen.getAllByText('Neighbor b')).toHaveLength(2);
  expect(screen.getByText(/via version prior/)).toBeInTheDocument();
  expect(screen.getByText('Neighbor c · pays × 1')).toBeInTheDocument();
  expect(screen.getByText('Neighbor b · historical × 1')).toBeInTheDocument();
  if (remaining) expect(screen.getByText('Neighbor b · pays × 1')).toBeInTheDocument();
  else expect(screen.queryByText(/Neighbor b · pays ×/)).toBeNull();
});
