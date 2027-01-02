// Types the client defines for itself: names for combinations of the generated
// types, and its reading of bodies the specifications publish as open objects.

import type {
  ReabstractOutcome,
  UnavailableVault,
  VaultConfigResponse,
  VaultConfigSections,
  VaultIdentityConfig,
} from './types';

export type VaultUnavailableReason = UnavailableVault['reason'];

// One item's refusal in a bulk result. The result components publish it as an
// open object and give these keys in its description.
export interface BulkItemErrorEnvelope {
  error: string;
  message: string;
  detail?: unknown;
}

// The stored configuration: its sections, and the version the read route adds.
export type VaultConfig = VaultConfigSections & Pick<VaultConfigResponse, 'config_version'>;

// The creation-time scaffold, as served by the default-config endpoint. The
// client fills the two identity fields the server cannot know and forwards
// the rest untouched, so the type says only that much.
export type DefaultVaultConfig = {
  vault: Pick<VaultIdentityConfig, 'name' | 'owner'> & { [key: string]: unknown };
  [key: string]: unknown;
};

// The five failure outcomes that count toward failed_count. Anything
// rendered as a failure keys on this rather than on 'llm_failure' alone:
// failed_count counts all five, so filtering to one of them shows a
// non-zero count above an empty list. 'no_readable_text' is not one: like
// 'skipped_pdf', it is reported without dispatch and counted apart.
export const REABSTRACT_FAILURE_OUTCOMES: readonly ReabstractOutcome[] = [
  'llm_failure',
  'still_skipped',
  'timeout',
  'interrupted',
  'dispatch_failed',
];
