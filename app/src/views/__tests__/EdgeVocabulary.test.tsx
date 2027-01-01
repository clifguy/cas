import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode } from 'react';
import { MemoryRouter, Outlet, Route, Routes } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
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
  const writes = vi.fn<(path: string, body: unknown) => Response | Promise<Response>>(() => Response.json({}));
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/edge-types')) return discover(path);
    if (path.endsWith('/documents/a')) return Response.json(doc);
    if (path.endsWith('/traverse')) return Response.json(await traverse(JSON.parse(String(init?.body)).edge_type));
    if (path.includes('/pending-metadata?')) return Response.json({ items: [], total_available: 0 });
    if (path.endsWith('/staging-edges')) return Response.json({
      items: [{ ...candidate('pays'), source_id: path.split('/')[2] }],
    });
    return writes(path, JSON.parse(String(init?.body)));
  });
  return { discover, writes, traverse };
}
// The graph draws in an effect after its controls appear. Tests wait for the
// expected draw, and one that never happens cannot borrow an earlier result.
beforeEach(() => {
  drawn = [];
  arrows = [];
});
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
  expect(screen.queryByRole('option', { name: /pays/ })).toBeNull();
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
  await waitFor(() => expect(drawn).toEqual(['pays', 'historical']));
  fireEvent.click(toggle);
  expect(drawn).toEqual(['historical']);
  expect(screen.getByRole('checkbox', { name: /Old relation/ })).toBeChecked();
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, description: 'Updated relation' }] }));
  refresh();
  expect(await screen.findByRole('checkbox', { name: /Updated relation/ })).toBeChecked();
  expect(screen.queryByRole('checkbox', { name: /Old relation/ })).toBeNull();
  await waitFor(() => expect(drawn).toEqual(['pays', 'historical']));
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
  expect(writes.mock.calls).toEqual(ids.map(id => ['/sage_vaults/one/staging-edges/row-' + id, { action: 'confirm' }]));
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
  expect(writes).toHaveBeenLastCalledWith('/sage_vaults/one/staging-edges/pays', { action: 'dismiss' });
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
  expect(screen.getByText('Refresh edge types')).toBeDisabled();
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

it('enables exactly the writable entries of the shared example', async () => {
  const example = resolve(
    dirname(fileURLToPath(import.meta.url)),
    '../../../../docs/fs/sage/examples/edge_vocabulary.example.json',
  );
  const { entries } = JSON.parse(readFileSync(example, 'utf-8')) as {
    entries: { edge_type: string; writable: boolean }[];
  };
  server(entries);
  render(view());

  const select = await open();
  await waitFor(() => expect(select).toBeEnabled());
  expect(screen.queryByRole('alert')).toBeNull();
  const options = Array.from((select as HTMLSelectElement).options).filter(option => option.value);
  expect(options).toHaveLength(11);
  expect(options.filter(option => !option.disabled).map(option => option.value))
    .toEqual(entries.filter(entry => entry.writable).map(entry => entry.edge_type));
  expect(options.filter(option => option.disabled).map(option => option.value))
    .toEqual(['authoritative_for', 'sync_target']);
});

it('shows an entry with an unknown origin and keeps creation enabled', async () => {
  const { writes } = server([{ ...definition, origin: 'imported' }]);
  writes.mockReturnValue(Response.json({ results: [{
    status: 'success', created: true, edge: { ...candidate('pays'), id: 'created', notes: 'Created here' },
  }] }));
  render(view());

  const select = await open();
  await waitFor(() => expect(select).toBeEnabled());
  expect(screen.queryByRole('alert')).toBeNull();
  const option = within(select).getByRole('option', { name: /^pays — imported · Purchase pays invoice$/ });
  expect(option).toBeEnabled();
  change(select, 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  expect(screen.getByText('Create')).toBeEnabled();
  fireEvent.click(screen.getByText('Create'));
  expect(writes).toHaveBeenCalledExactlyOnceWith('/sage_vaults/one/edges', {
    items: [{ edge_type: 'pays', source_id: 'a', target_id: 'b' }],
  });
  await screen.findByText(/Created here/);
});

it('keeps the vocabulary when a description is blank only to JavaScript', async () => {
  server([{ ...definition, description: '\uFEFF' }]);
  render(view());
  const select = await open();
  await waitFor(() => {
    expect(screen.queryByRole('alert')).toBeNull();
    expect(select).toBeEnabled();
  });
  const option = within(select).getByRole('option', { name: /^pays/ });
  expect(option).toHaveValue('pays');
  expect(option).toBeEnabled();
});

it.each([
  ['no-break space description', [{ ...definition, description: '\u00A0' }]],
  ['duplicate name', [definition, { ...definition, writable: false }]],
  ['blank description', [{ ...definition, description: ' ' }]],
  ['missing description', [{ ...definition, description: undefined }]],
  ['blank name', [{ ...definition, edge_type: ' ' }]],
])('refuses an invalid declaration: %s', async (_, entries) => {
  const { writes } = server(entries);
  render(view());
  await open();
  expect(await screen.findByRole('alert')).toHaveTextContent(/Invalid or duplicate/);
  expect(screen.getByText('Create')).toBeDisabled();
  expect(writes).not.toHaveBeenCalled();
});

it('resets graph filters across vaults', async () => {
  server([definition]);
  const { rerender } = render(view('one', true));
  fireEvent.click(await screen.findByRole('checkbox', { name: /pays/ }));
  await waitFor(() => expect(drawn).toEqual(['historical']));
  rerender(view('two', true));
  expect(await screen.findByRole('checkbox', { name: /Purchase pays invoice/ })).toBeChecked();
  await waitFor(() => expect(drawn).toEqual(['pays', 'historical']));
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
    await waitFor(() => expect(arrows).toMatchObject([
      { from: 'a', to: 'b', label: '', smooth: { enabled: true, type: 'curvedCCW' }, title: { textContent: 'pays' } },
      { from: 'b', to: 'a', label: '', smooth: { enabled: true, type: 'curvedCCW' }, title: { textContent: 'historical' } },
    ]));
    fireEvent.click(screen.getByRole('checkbox', { name: /Purchase pays invoice/ }));
    expect(drawn).toEqual(['historical']);
    expect(arrows[0]).toMatchObject({ from: 'b', to: 'a' });
  } else {
    await screen.findByText('historical');
    expect(screen.getAllByText('Neighbor b')).toHaveLength(2);
    expect(screen.queryByText(/Additional relationships/)).toBeNull();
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
    await waitFor(() => expect(drawn).toEqual(['pays', 'historical']));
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
    await waitFor(() => expect(drawn).toEqual(['pays']));
    fireEvent.click(screen.getByRole('checkbox', { name: /missing/ }));
    expect(screen.queryByText(/missing × 1/)).toBeNull();
    expect(screen.getByText(/pays × 1/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: 'Active' }));
    expect(screen.queryByText(/pays × 1/)).toBeNull();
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
  await waitFor(() => expect(drawn).toEqual(['pays']));
});

it.each([true, false])('preserves a draft when Core returns an existing edge, loaded=%s', async loaded => {
  const { writes, traverse } = server([{ ...definition, resolution_policy: 'transitive_target' }]);
  const existing = neighbor('pays', 'b');
  const originalNote = 'Original traversal note';
  const loadedRow = { ...existing, edge: { ...existing.edge, notes: originalNote } };
  const snapshotText = loaded ? `- ${originalNote}` : 'No edges for this document.';
  traverse.mockReturnValue({ nodes: loaded ? [loadedRow] : [] });
  writes.mockReturnValue(Response.json({ results: [{
    status: 'success', created: false, edge: { ...existing.edge, notes: 'Stored note' },
  }] }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  change(screen.getByPlaceholderText('document_id on target chain'), 'b1');
  change(screen.getByPlaceholderText('Brief description'), 'Draft note');
  change(screen.getByPlaceholderText('Why this edge exists'), 'Draft reason');
  expect(screen.getByText(snapshotText)).toBeVisible();
  fireEvent.click(screen.getByText('Create'));
  expect(await screen.findByText(/already exists.*not saved/)).toHaveTextContent(
    `pays to ${loaded ? 'Neighbor b' : 'b'} · Stored policy: none · Stored note`,
  );
  expect(writes).toHaveBeenCalledExactlyOnceWith('/sage_vaults/one/edges', { items: [{
    source_id: 'a', target_id: 'b', edge_type: 'pays', target_valid_from_version: 'b1',
    notes: 'Draft note', rationale: 'Draft reason',
  }] });
  expect(screen.queryAllByRole('link', { name: 'Neighbor b' })).toHaveLength(loaded ? 1 : 0);
  expect(screen.getByText(snapshotText)).toBeVisible();
  expect(screen.getByRole('combobox')).toHaveValue('pays');
  expect(screen.getByPlaceholderText('Enter document ID')).toHaveValue('b');
  expect(screen.getByPlaceholderText('document_id on target chain')).toHaveValue('b1');
  expect(screen.getByPlaceholderText('Brief description')).toHaveValue('Draft note');
  expect(screen.getByPlaceholderText('Why this edge exists')).toHaveValue('Draft reason');
});

// A match may be one the walk counted, one it left out, or one written since.
// The reply cannot tell them apart, so only a new relationship changes the list.
it.each([false, true])('changes the loaded relationships only for a new one, created=%s', async created => {
  const { writes, traverse } = server([definition]);
  const prior = neighbor('pays', 'b', 'prior', 'b');
  traverse.mockImplementation(type => {
    if (type) throw new Error('unavailable');
    return { nodes: [{ ...prior, edge_counts: { pays: 2, historical: 1 } }] };
  });
  writes.mockImplementation(() => Response.json({ results: [{
    status: 'success', created,
    edge: { ...candidate('pays'), id: 'current', notes: 'Current match', valid_until_version: created ? null : 'a' },
  }] }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  for (let attempt = 0; attempt < (created ? 1 : 2); attempt++) {
    fireEvent.click(screen.getByText('Create'));
    await screen.findByText(/Current match/);
  }
  if (!created) expect(screen.getByText(/already exists.*tombstoned.*not saved/)).toBeInTheDocument();
  expect(writes).toHaveBeenCalledTimes(created ? 1 : 2);
  expect(screen.getAllByRole('link', { name: 'Neighbor b' })).toHaveLength(created ? 2 : 1);
  expect(screen.getByText(/via version prior/)).toBeInTheDocument();
  expect(screen.getByText('Neighbor b · pays × 1')).toBeInTheDocument();
  expect(screen.getByText('Neighbor b · historical × 1')).toBeInTheDocument();
});

it('sends one write while pending, then starts the next draft without a type', async () => {
  const { writes } = server([definition]);
  let finish!: (response: Response) => void;
  writes.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'b');
  fireEvent.click(screen.getByText('Create'));
  expect(screen.getByText('Create')).toBeDisabled();
  fireEvent.click(screen.getByText('Create'));
  expect(writes).toHaveBeenCalledTimes(1);
  await act(async () => finish(Response.json({ results: [{
    status: 'success', created: true, edge: { ...candidate('pays'), id: 'new', notes: 'Made' },
  }] })));
  await screen.findByText(/Made/);
  expect(await open()).toHaveValue('');
});

it('requires a new choice after a refusal even when the type is still offered', async () => {
  const { writes } = server([definition]);
  writes.mockReturnValue(Response.json({ results: [{ status: 'error', error: { error: 'not_found', message: 'No such target' } }] }));
  render(view());
  change(await open(), 'pays');
  change(screen.getByPlaceholderText('Enter document ID'), 'typo');
  fireEvent.click(screen.getByText('Create'));
  await screen.findByText(/No such target/);
  await screen.findByRole('option', { name: /pays/ });
  expect(screen.getByRole('combobox')).toHaveValue('');
  expect(screen.getByPlaceholderText('Enter document ID')).toHaveValue('typo');
});

it('keeps the newest vocabulary when refusals refresh it out of order', async () => {
  const { discover, writes } = server([definition]);
  const rows = ['first', 'second'].map(id => ({ ...candidate('pays'), id }));
  render(<MemoryRouter><EdgeReview vaultId="one" edges={rows} /></MemoryRouter>);
  await screen.findByText('auxiliary · Purchase pays invoice');
  const stale: ((response: Response) => void)[] = [];
  const refusals: ((response: Response) => void)[] = [];
  discover.mockReturnValueOnce(new Promise(resolve => { stale.push(resolve); }));
  discover.mockResolvedValueOnce(Response.json({ entries: [{ ...definition, description: 'Newest' }] }));
  writes.mockImplementation(() => new Promise(resolve => { refusals.push(resolve); }));
  const refusal = () => Response.json({ code: 'invalid_parameter', message: 'Refused' }, { status: 422 });
  fireEvent.click(screen.getAllByText('Confirm All')[0]);
  await act(async () => refusals[0](refusal()));
  await waitFor(() => expect(discover).toHaveBeenCalledTimes(2));
  await act(async () => refusals[1](refusal()));
  await screen.findByText('auxiliary · Newest');
  await act(async () => stale[0](Response.json({ entries: [{ ...definition, description: 'Stale' }] })));
  expect(screen.getByText('auxiliary · Newest')).toBeInTheDocument();
  expect(discover).toHaveBeenCalledTimes(3);
});

it('disables global confirmation when nothing staged is available', async () => {
  server([{ ...definition, writable: false }]);
  render(<MemoryRouter><EdgeReview vaultId="one" edges={[candidate('pays')]} /></MemoryRouter>);
  await screen.findByText(/unavailable for creation/);
  expect(screen.getAllByText('Confirm All')[0]).toBeDisabled();
});

it('adds only counted, unseen rows of the requested type from a filtered walk', async () => {
  const { traverse } = server([definition]);
  const shown = { ...neighbor('pays', 'b'), edge_counts: { pays: 2 } };
  const mixed = { ...neighbor('constructor', 'c'), edge_counts: { constructor: 1, pays: 1 } };
  const wrongType = { ...neighbor('historical', 'c'), edge: { ...neighbor('historical', 'c').edge, id: 'wrong-type' } };
  const sibling = { ...neighbor('pays', 'c'), edge: { ...neighbor('pays', 'c').edge, id: 'sibling' } };
  const uncounted = { ...neighbor('pays', 'd'), edge: { ...neighbor('pays', 'd').edge, id: 'uncounted' } };
  traverse.mockImplementation(type => ({
    nodes: type === 'pays' ? [shown, wrongType, sibling, uncounted] : [shown, mixed],
  }));
  render(view());
  await screen.findByText('Neighbor b · pays × 1');
  expect(screen.getByText('constructor')).toBeInTheDocument();
  expect(screen.getAllByRole('link').map(link => link.textContent).filter(text => text?.startsWith('Neighbor')))
    .toEqual(['Neighbor b', 'Neighbor c', 'Neighbor c']);
  expect(screen.queryByText('historical')).toBeNull();
  expect(screen.queryByText(/Neighbor c · pays/)).toBeNull();
});

it('spreads same-direction arrows to both sides of a straight one', async () => {
  const { traverse } = server([definition]);
  const names = ['pays', 'historical', 'covers'];
  traverse.mockImplementation(type => ({ nodes: [{
    ...neighbor(type ?? 'pays', 'b'),
    edge_counts: Object.fromEntries((type ? [type] : names).map(name => [name, 1])),
  }] }));
  render(view('one', true));
  await waitFor(() => expect(arrows).toMatchObject([
    { smooth: { enabled: true, type: 'curvedCCW' } },
    { smooth: { enabled: false } },
    { smooth: { enabled: true, type: 'curvedCW' } },
  ]));
});

it('ignores a graph load that finishes after a newer one', async () => {
  const { traverse } = server([definition]);
  let finish!: (value: unknown) => void;
  traverse.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  traverse.mockReturnValueOnce({ nodes: [neighbor('covers', 'b')] });
  // Strict mode runs the load effect twice, so the first reply is out of date.
  render(<StrictMode>{view('one', true)}</StrictMode>);
  await waitFor(() => expect(drawn).toEqual(['covers']));
  await act(async () => finish({ nodes: [neighbor('pays', 'b')] }));
  expect(drawn).toEqual(['covers']);
  expect(traverse).toHaveBeenCalledTimes(2);
});

const supersedes = { ...definition, edge_type: 'supersedes', description: 'Replaces an earlier version' };
const references = { ...definition, edge_type: 'references', description: 'Refers to another document' };

const stagingIds = {
  supersedes: '00000000-0000-4000-8000-00000000000a',
  references: '00000000-0000-4000-8000-00000000000b',
};

async function reviewCandidates(...types: (keyof typeof stagingIds)[]) {
  const { writes } = server([supersedes, references]);
  const rows = types.map(type => ({ ...candidate(type), id: stagingIds[type] }));
  render(<MemoryRouter><EdgeReview vaultId="one" edges={rows} /></MemoryRouter>);
  await screen.findByText(types.includes('supersedes') ? /Replaces an earlier version/ : /Refers to another document/);
  return writes;
}

it('disables Confirm for a supersedes candidate and keeps Dismiss', async () => {
  const writes = await reviewCandidates('supersedes');
  expect(screen.getByText('Confirm')).toBeDisabled();
  const buttons = screen.getAllByText('Confirm All');
  expect(buttons).toHaveLength(2);
  for (const button of buttons) expect(button).toBeDisabled();
  expect(screen.getByText('Dismiss All')).toBeEnabled();
  fireEvent.click(screen.getByText('Dismiss'));
  await screen.findByText('No edges pending review.');
  expect(writes.mock.calls).toEqual([['/sage_vaults/one/staging-edges/' + stagingIds.supersedes, { action: 'dismiss' }]]);
});

it('explains in the supersedes group why its candidates cannot be confirmed', async () => {
  await reviewCandidates('supersedes', 'references');
  const header = screen.getByRole('heading', { name: 'supersedes' }).parentElement!;
  expect(within(header).getByText(/cannot be confirmed.*supersede.*lifecycle.*dismiss/i)).toBeInTheDocument();
});

it('whole-list Confirm All sends no request for a supersedes candidate', async () => {
  const writes = await reviewCandidates('supersedes', 'references');
  fireEvent.click(screen.getAllByText('Confirm All')[0]);
  await waitFor(() => expect(screen.queryByRole('heading', { name: 'references' })).not.toBeInTheDocument());
  expect(writes.mock.calls).toEqual([['/sage_vaults/one/staging-edges/' + stagingIds.references, { action: 'confirm' }]]);
  expect(screen.getAllByText('Confirm All')[0]).toBeDisabled();
});

it('shows the constraint and the hint when a confirmation is refused', async () => {
  const writes = await reviewCandidates('references');
  writes.mockReturnValueOnce(Response.json({
    code: 'invalid_parameter', message: 'Invalid edge_id',
    detail: { constraint: 'Cannot confirm', hint: 'Dismiss this candidate.' },
  }, { status: 422 }));
  fireEvent.click(screen.getByText('Confirm'));
  expect(await screen.findByText(/Cannot confirm.*Dismiss this candidate\./)).toBeInTheDocument();
});

it('still confirms a references candidate', async () => {
  const writes = await reviewCandidates('references');
  fireEvent.click(screen.getByText('Confirm'));
  await screen.findByText('No edges pending review.');
  expect(writes.mock.calls).toEqual([['/sage_vaults/one/staging-edges/' + stagingIds.references, { action: 'confirm' }]]);
});
