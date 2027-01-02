import { describe, it, expect, vi, beforeEach } from 'vitest';
import * as client from '../client';
import { getDefaultVaultConfig, listVaults } from '../vaults';
import type { VaultListResponse, VaultSummary } from '../types';
import type { DefaultVaultConfig } from '../appTypes';

vi.mock('../client', async () => {
  const actual = await vi.importActual<typeof import('../client')>('../client');
  return { ...actual, apiGet: vi.fn() };
});

const apiGetMock = vi.mocked(client.apiGet);

describe('getDefaultVaultConfig', () => {
  beforeEach(() => {
    apiGetMock.mockReset();
  });

  it('issues GET to the default-config path with the vault id as a query parameter', async () => {
    const served = { vault: { id: 'my_vault' } } as unknown as DefaultVaultConfig;
    apiGetMock.mockResolvedValue(served);

    const result = await getDefaultVaultConfig('my_vault');

    expect(apiGetMock).toHaveBeenCalledWith('/sage_vaults/default-config?vault_id=my_vault');
    expect(result).toBe(served);
  });

  it('encodes the vault id rather than splicing it into the query raw', async () => {
    apiGetMock.mockResolvedValue({} as DefaultVaultConfig);

    await getDefaultVaultConfig('a&b=c');

    expect(apiGetMock).toHaveBeenCalledWith('/sage_vaults/default-config?vault_id=a%26b%3Dc');
  });
});

describe('listVaults', () => {
  beforeEach(() => {
    apiGetMock.mockReset();
  });

  it('returns the whole listing, unavailable vaults included', async () => {
    const vaults = [{ id: 'a' }, { id: 'b' }] as unknown as VaultSummary[];
    const served: VaultListResponse = {
      vaults,
      count: 2,
      unavailable_vaults: [{ id: 'c', reason: 'load_failed' }],
      inventory_complete: true,
      read_meta: { success: true, body_present: false, server_build: '1.0.0+abc' },
    };
    apiGetMock.mockResolvedValue(served);

    const result = await listVaults();

    expect(apiGetMock).toHaveBeenCalledWith('/sage_vaults');
    expect(result).toBe(served);
  });
});
