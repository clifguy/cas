// Smoke tests of the production bundle, served by the standalone backend.
// Run with `npm run test:e2e:built` (playwright.built.config.ts).
//
// Only the vault list is stubbed. Other API calls reach the backend, which has
// no SAGE to forward to and answers 503, so failed requests are expected here;
// uncaught errors and policy violations are not.

import { test as base, expect } from '@playwright/test';

const test = base.extend<{ faults: string[] }>({
  // Collects page faults, and fails any test that ends with one.
  faults: [
    async ({ page }, use) => {
      const faults: string[] = [];
      page.on('pageerror', error => faults.push(`uncaught: ${error.message}`));
      await page.exposeFunction('reportPolicyViolation', (detail: string) => {
        faults.push(`policy: ${detail}`);
      });
      await page.addInitScript(() => {
        document.addEventListener('securitypolicyviolation', event => {
          (window as unknown as { reportPolicyViolation(detail: string): void })
            .reportPolicyViolation(`${event.violatedDirective} ${event.blockedURI}`);
        });
      });
      await page.route('**/sage_vaults', route => route.fulfill({ json: { vaults: [
        { id: 'one', name: 'One', lifecycle_states: [{ value: 'active', label: 'Active' }] },
      ] } }));
      await use(faults);
      expect(faults).toEqual([]);
    },
    { auto: true },
  ],
});

test('the built client starts under the enforced page policy', async ({ page }) => {
  const response = await page.goto('/');
  expect(response?.headers()['content-security-policy']).toContain("script-src 'self'");

  await expect(page).toHaveURL(/\/dashboard$/);
  await expect(page.getByRole('link', { name: 'Maintenance' })).toBeVisible();
  await expect(page.getByRole('combobox').first()).toHaveValue('one');

  const scripts = await page.locator('script').evaluateAll(
    elements => elements.map(element => element.getAttribute('src') ?? 'inline'),
  );
  expect(scripts.length).toBeGreaterThan(0);
  for (const script of scripts) expect(script).toMatch(/^\/assets\//);
});

test('client-side navigation reaches a view', async ({ page }) => {
  await page.goto('/');
  await page.getByRole('link', { name: 'Maintenance' }).click();
  await expect(page).toHaveURL(/\/maintenance$/);
  await expect(page.getByTestId('maintenance-panel')).toBeVisible();
});

test('a deep link loads its view directly', async ({ page }) => {
  await page.goto('/maintenance');
  await expect(page).toHaveURL(/\/maintenance$/);
  await expect(page.getByTestId('maintenance-panel')).toBeVisible();
});
