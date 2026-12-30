import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, act, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useParams } from 'react-router';
import App from './App';
import { resolveInitialVaultId } from './activeVault';
import * as vaultsApi from './api/vaults';
import * as authApi from './api/auth';
import { ApiError, notifyAuthRequired } from './api/client';
import type { SessionInfo, UserClaims, VaultListResponse, VaultSummary } from './api/types';

const pending = <T,>(): Promise<T> => new Promise<T>(() => {});

vi.mock('./api/vaults', () => ({
  listVaults: vi.fn(),
  createVault: vi.fn(() => pending()),
  getDefaultVaultConfig: vi.fn(() => pending()),
  getVaultStats: vi.fn(() => pending()),
  getVaultConfig: vi.fn(() => pending()),
  updateVaultConfig: vi.fn(() => pending()),
}));

vi.mock('./api/auth', () => ({
  getSession: vi.fn(),
  beginLogin: vi.fn(),
  logout: vi.fn(),
}));

vi.mock('./views/Dashboard', () => ({ default: () => <h1>Dashboard view</h1> }));
vi.mock('./views/Ingest', () => ({ default: () => <h1>Ingest view</h1> }));
vi.mock('./views/Review', () => ({ default: () => <h1>Review view</h1> }));
vi.mock('./views/Search', () => ({ default: () => <h1>Search view</h1> }));
vi.mock('./views/Settings', () => ({ default: () => <h1>Settings view</h1> }));
vi.mock('./components/MaintenancePanel', () => ({ default: () => <h1>Maintenance view</h1> }));
vi.mock('./views/DocumentDetail', () => ({
  default: function DocumentDetail() {
    return <h1>Document {useParams().id}</h1>;
  },
}));
vi.mock('./views/GraphExplorer', () => ({
  default: function GraphExplorer() {
    return <h1>Graph {useParams().id}</h1>;
  },
}));

const listVaultsMock = vi.mocked(vaultsApi.listVaults);
const getSessionMock = vi.mocked(authApi.getSession);
const logoutMock = vi.mocked(authApi.logout);

const AUTH_USER: UserClaims = { subject: 's', name: 'Test User', email: 'test@example.com' };
const AUTHENTICATED: SessionInfo = { authenticated: true, user: AUTH_USER };

function listing(
  vaults: VaultSummary[],
  rest: Partial<VaultListResponse> = {},
): VaultListResponse {
  return {
    vaults,
    count: vaults.length,
    unavailable_vaults: [],
    inventory_complete: true,
    ...rest,
  };
}

function makeVault(id: string, name: string): VaultSummary {
  return {
    id,
    name,
    description: null,
    document_count: 0,
    doc_types: [],
    lifecycle_states: [],
    adapters: [],
    projects: [],
  };
}

const TWO_VAULTS: VaultSummary[] = [
  makeVault('cas', 'CAS'),
  makeVault('other', 'Other'),
];

const memoryStore: Record<string, string> = {};
const localStorageMock = {
  getItem: (key: string) => (key in memoryStore ? memoryStore[key] : null),
  setItem: (key: string, value: string) => {
    memoryStore[key] = String(value);
  },
  removeItem: (key: string) => {
    delete memoryStore[key];
  },
  clear: () => {
    for (const k of Object.keys(memoryStore)) delete memoryStore[k];
  },
  key: (i: number) => Object.keys(memoryStore)[i] ?? null,
  get length() {
    return Object.keys(memoryStore).length;
  },
};

vi.stubGlobal('localStorage', localStorageMock);

beforeEach(() => {
  window.history.replaceState(null, '', '/');
  listVaultsMock.mockReset();
  getSessionMock.mockReset();
  // Default the gate to an authenticated session so the existing vault-selection
  // tests reach the app shell. Auth-gate tests below override per case.
  getSessionMock.mockResolvedValue(AUTHENTICATED);
  logoutMock.mockReset();
  logoutMock.mockResolvedValue(undefined);
  localStorageMock.clear();
});

describe('App — vault selection persistence (component)', () => {
  it('1: persists vault id to localStorage when the user changes selection', async () => {
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));
    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    const select = screen.getByRole('combobox') as HTMLSelectElement;
    await userEvent.selectOptions(select, 'other');

    expect(localStorage.getItem('cas.activeVault')).toBe('other');
  });

  it('2: restores persisted vault id on mount when it exists in the loaded list', async () => {
    localStorage.setItem('cas.activeVault', 'other');
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    const select = screen.getByRole('combobox') as HTMLSelectElement;
    expect(select.value).toBe('other');
  });

  it('3: falls back to vaults[0] and rewrites storage when persisted id is no longer in the list', async () => {
    localStorage.setItem('cas.activeVault', 'deleted_vault');
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    const select = screen.getByRole('combobox') as HTMLSelectElement;
    expect(select.value).toBe('cas');
    expect(localStorage.getItem('cas.activeVault')).toBe('cas');
  });

  it('4: falls back to vaults[0] and writes storage when localStorage is empty', async () => {
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    const select = screen.getByRole('combobox') as HTMLSelectElement;
    expect(select.value).toBe('cas');
    expect(localStorage.getItem('cas.activeVault')).toBe('cas');
  });
});

describe('App — auth gate (component)', () => {
  const signInButton = () => screen.queryByRole('button', { name: /sign in with microsoft/i });
  const signOutButton = () => screen.queryByRole('button', { name: /^sign out$/i });

  it('D1: an authenticated session renders the shell and fetches the vault list', async () => {
    getSessionMock.mockResolvedValue(AUTHENTICATED);
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    expect(listVaultsMock).toHaveBeenCalled();
  });

  it('D2: an unauthenticated session renders the interstitial and does NOT fetch vaults', async () => {
    getSessionMock.mockResolvedValue({ authenticated: false, user: null });

    render(<App />);
    await waitFor(() => expect(signInButton()).toBeInTheDocument());

    expect(screen.queryByRole('combobox')).toBeNull();
    expect(listVaultsMock).not.toHaveBeenCalled();
  });

  it('D3: the local profile (auth_not_configured) renders the shell, no interstitial', async () => {
    getSessionMock.mockRejectedValue(new ApiError('auth_not_configured', 'auth not configured', { status: 503 }));
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    expect(signInButton()).toBeNull();
    expect(listVaultsMock).toHaveBeenCalled();
  });

  it('D4: an unexpected session-check failure surfaces an error, not the shell or sign-in', async () => {
    getSessionMock.mockRejectedValue(new ApiError('internal_error', 'boom', { status: 500 }));

    render(<App />);
    await waitFor(() => expect(screen.getByText(/error: boom/i)).toBeInTheDocument());

    expect(screen.queryByRole('combobox')).toBeNull();
    expect(signInButton()).toBeNull();
    expect(listVaultsMock).not.toHaveBeenCalled();
  });

  it('D5: a mid-session auth_required signal returns the user to the interstitial', async () => {
    getSessionMock.mockResolvedValue(AUTHENTICATED);
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    act(() => {
      notifyAuthRequired();
    });

    await waitFor(() => expect(signInButton()).toBeInTheDocument());
    expect(screen.queryByRole('combobox')).toBeNull();
  });

  it('D6: signing out ends the session and returns to the interstitial', async () => {
    getSessionMock.mockResolvedValue(AUTHENTICATED);
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    const button = signOutButton();
    expect(button).not.toBeNull();
    await userEvent.click(button as HTMLElement);

    expect(logoutMock).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(signInButton()).toBeInTheDocument());
  });

  it('D7: the local profile shows no sign-out control (no session to end)', async () => {
    getSessionMock.mockRejectedValue(new ApiError('auth_not_configured', 'auth not configured', { status: 503 }));
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);
    await waitFor(() => expect(screen.getByRole('combobox')).toBeInTheDocument());

    expect(signOutButton()).toBeNull();
  });
});

describe('resolveInitialVaultId (pure)', () => {
  const twoVaults = [makeVault('a', 'A'), makeVault('b', 'B')];

  it('5: returns the persisted id when it is present in the vault list', () => {
    expect(resolveInitialVaultId(twoVaults, 'b')).toBe('b');
  });

  it('6: returns vaults[0].id when the persisted id is not in the vault list', () => {
    expect(resolveInitialVaultId(twoVaults, 'stale')).toBe('a');
  });

  it('7: returns vaults[0].id when no persisted id is present', () => {
    expect(resolveInitialVaultId(twoVaults, null)).toBe('a');
  });

  it('8: returns the empty string when the vault list is empty', () => {
    expect(resolveInitialVaultId([], 'anything')).toBe('');
  });
});

describe('App — routing', () => {
  it.each(['/missing-page', '/documents/example/removed'])('shows an unmatched path inside the shell: %s', async (path) => {
    window.history.replaceState(null, '', path);
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));

    render(<App />);

    expect(await screen.findByRole('heading', { name: 'Page not found' })).toBeInTheDocument();
    const main = within(screen.getByRole('main'));
    expect(main.getByText(path, { exact: true })).toBeInTheDocument();
    expect(main.getByRole('link', { name: 'Go to dashboard' })).toHaveAttribute('href', '/dashboard');
    expect(screen.getByRole('navigation')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Search' })).toHaveAttribute('href', '/search');
    expect(screen.getByRole('combobox')).toHaveValue('cas');
    expect(screen.getByRole('option', { name: 'Other' })).toBeInTheDocument();

    await userEvent.click(main.getByRole('link', { name: 'Go to dashboard' }));
    expect(await screen.findByRole('heading', { name: 'Dashboard view' })).toBeInTheDocument();
    expect(window.location.pathname).toBe('/dashboard');
  });

  it('can change vault from an unmatched path', async () => {
    window.history.replaceState(null, '', '/missing-page');
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));
    render(<App />);
    await screen.findByRole('heading', { name: 'Page not found' });

    await userEvent.selectOptions(screen.getByRole('combobox'), 'other');

    expect(screen.getByRole('combobox')).toHaveValue('other');
    expect(localStorage.getItem('cas.activeVault')).toBe('other');
    expect(await screen.findByRole('heading', { name: 'Dashboard view' })).toBeInTheDocument();
  });

  it.each([
    ['/dashboard', 'Dashboard view'],
    ['/ingest', 'Ingest view'],
    ['/review', 'Review view'],
    ['/search', 'Search view'],
    ['/maintenance', 'Maintenance view'],
    ['/settings', 'Settings view'],
    ['/documents/example', 'Document example'],
    ['/documents/example/graph', 'Graph example'],
  ])('keeps the existing route: %s', async (path, heading) => {
    window.history.replaceState(null, '', path);
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));
    render(<App />);

    expect(await screen.findByRole('heading', { name: heading })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Page not found' })).not.toBeInTheDocument();
    expect(screen.getByRole('combobox')).toBeInTheDocument();
    expect(window.location.pathname).toBe(path);
  });

  it('redirects the index to dashboard', async () => {
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));
    render(<App />);

    expect(await screen.findByRole('heading', { name: 'Dashboard view' })).toBeInTheDocument();
    expect(window.location.pathname).toBe('/dashboard');
  });

  it('requires sign-in even for an unmatched path', async () => {
    window.history.replaceState(null, '', '/missing-page');
    getSessionMock.mockResolvedValue({ authenticated: false, user: null });
    render(<App />);

    expect(await screen.findByRole('button', { name: /sign in with microsoft/i })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Page not found' })).not.toBeInTheDocument();
    expect(listVaultsMock).not.toHaveBeenCalled();
  });
});

describe('App — vaults the server cannot serve', () => {
  it('names an unavailable vault without offering it for selection', async () => {
    localStorage.setItem('cas.activeVault', 'broken');
    listVaultsMock.mockResolvedValue(
      listing(TWO_VAULTS, {
        unavailable_vaults: [{ id: 'broken', reason: 'configuration_invalid' }],
      }),
    );
    render(<App />);

    const notice = await screen.findByRole('status');
    expect(notice).toHaveTextContent('broken');
    expect(notice).toHaveTextContent('its configuration is invalid');
    expect(screen.getAllByRole('option').map(o => (o as HTMLOptionElement).value)).toEqual(
      TWO_VAULTS.map(v => v.id),
    );
    expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe(TWO_VAULTS[0].id);
  });

  it('shows no notice when every vault is served', async () => {
    listVaultsMock.mockResolvedValue(listing(TWO_VAULTS));
    render(<App />);

    expect(await screen.findByRole('combobox')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('does not call the server empty when its only vault is unavailable', async () => {
    listVaultsMock.mockResolvedValue(
      listing([], { unavailable_vaults: [{ id: 'broken', reason: 'load_failed' }] }),
    );
    render(<App />);

    expect(await screen.findByRole('status')).toHaveTextContent('broken');
    expect(screen.queryByText('No vaults configured.')).not.toBeInTheDocument();
  });

  it('says when the server could not read its vault inventory', async () => {
    listVaultsMock.mockResolvedValue(listing([], { inventory_complete: false }));
    render(<App />);

    expect(await screen.findByRole('status')).toHaveTextContent(
      'could not read its list of vaults',
    );
    expect(screen.queryByText('No vaults configured.')).not.toBeInTheDocument();
  });

  it('accepts a listing from a server that predates the availability fields', async () => {
    const older = { vaults: TWO_VAULTS, count: TWO_VAULTS.length };
    listVaultsMock.mockResolvedValue(older as VaultListResponse);
    render(<App />);

    expect(await screen.findByRole('combobox')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });

  it('reports no vaults only when the server has none', async () => {
    listVaultsMock.mockResolvedValue(listing([]));
    render(<App />);

    expect(await screen.findByText('No vaults configured.')).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
  });
});
