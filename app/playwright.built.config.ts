import { defineConfig } from '@playwright/test';

// Runs against the production bundle served by the standalone backend, rather
// than the development server. The backend has no SAGE behind it: the specs stub
// the API responses they rely on, so there is no seed and no global setup.
const ORIGIN = 'http://127.0.0.1:8971';

export default defineConfig({
  testDir: './e2e',
  testMatch: ['built/*.spec.ts', 'parallel-relationships.spec.ts'],
  use: {
    baseURL: ORIGIN,
  },
  webServer: {
    command: 'cd .. && .venv/bin/python -m app.backend --port 8971',
    url: `${ORIGIN}/health`,
    env: { CAS_BFF_CSP_ENFORCE: '1' },
    // A server already on this port could be serving some other build.
    reuseExistingServer: false,
  },
});
