import type { UnavailableVault } from '../api/types';
import type { VaultUnavailableReason } from '../api/appTypes';

const REASONS: Record<VaultUnavailableReason, string> = {
  configuration_missing: 'it has no stored configuration',
  configuration_invalid: 'its configuration is invalid',
  storage_outdated: 'its storage is outdated or incomplete',
  load_failed: 'it failed to load',
  storage_absent: 'its storage is missing',
  storage_error: 'its storage is not responding',
};

interface VaultAvailabilityNoticeProps {
  unavailableVaults: UnavailableVault[];
  inventoryComplete: boolean;
}

/** Names the vaults the server cannot serve. Renders nothing when all is well. */
export default function VaultAvailabilityNotice({
  unavailableVaults,
  inventoryComplete,
}: VaultAvailabilityNoticeProps) {
  if (unavailableVaults.length === 0 && inventoryComplete) return null;
  return (
    <div
      role="status"
      style={{
        marginTop: 12,
        padding: 8,
        border: '1px solid #e0a800',
        borderRadius: 4,
        background: '#fff8e1',
        fontSize: 12,
        overflowWrap: 'anywhere',
      }}
    >
      {!inventoryComplete && (
        <div>The server could not read its list of vaults, so some may be missing here.</div>
      )}
      {unavailableVaults.length > 0 && (
        <>
          <div style={{ fontWeight: 600 }}>Unavailable vaults</div>
          <ul style={{ margin: '4px 0', paddingLeft: 16 }}>
            {unavailableVaults.map(v => (
              <li key={v.id}>
                {v.id}: {REASONS[v.reason]}
              </li>
            ))}
          </ul>
        </>
      )}
      <div>An administrator needs to repair this. Do not create a replacement vault.</div>
    </div>
  );
}
