import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e',
  // These need the production bundle; see playwright.built.config.ts.
  testIgnore: 'built/**',
  globalSetup: './e2e/global-setup.ts',
  use: {
    baseURL: 'http://localhost:5173',
  },
  webServer: [
    {
      command: 'cd .. && .venv/bin/python -m sage',
      url: 'http://localhost:8000/sage_vaults',
      reuseExistingServer: true,
    },
    {
      command: 'npm run dev',
      url: 'http://localhost:5173',
      reuseExistingServer: true,
    },
  ],
});
