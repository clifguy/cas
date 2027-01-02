import { apiGet, apiPost, apiPut, pathSegment, queryString } from './client';
import type {
  DefaultVaultConfigQuery,
  VaultListResponse,
  VaultSummary,
  VaultStats,
  UpdateConfigResponse,
  UpdateVaultConfigRequest,
  CreateVaultRequest,
} from './types';
import type { VaultConfig, DefaultVaultConfig } from './appTypes';

export async function listVaults(): Promise<VaultListResponse> {
  return apiGet<VaultListResponse>('/sage_vaults');
}

export async function getVaultStats(vaultId: string): Promise<VaultStats> {
  return apiGet<VaultStats>(`/sage_vaults/${pathSegment(vaultId)}/stats`);
}

export async function getVaultConfig(vaultId: string): Promise<VaultConfig> {
  return apiGet<VaultConfig>(`/sage_vaults/${pathSegment(vaultId)}/config`);
}

export async function updateVaultConfig(
  vaultId: string,
  sections: UpdateVaultConfigRequest,
): Promise<UpdateConfigResponse> {
  return apiPut<UpdateConfigResponse>(`/sage_vaults/${pathSegment(vaultId)}/config`, sections);
}

// The scaffold a vault with this id would be created with. Served rather
// than assembled here: the server derives the storage and brain roots, and
// a second copy of the rest drifts from the first.
export async function getDefaultVaultConfig(vaultId: string): Promise<DefaultVaultConfig> {
  const query = { vault_id: vaultId } satisfies DefaultVaultConfigQuery;
  return apiGet<DefaultVaultConfig>(`/sage_vaults/default-config?${queryString(query)}`);
}

export async function createVault(config: Record<string, unknown>): Promise<VaultSummary> {
  const body: CreateVaultRequest = { config };
  return apiPost<VaultSummary>('/sage_vaults', body);
}
