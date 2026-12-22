// A Playwright `test` that fails when the page raises an uncaught error or
// violates its content-security policy before the test's last assertion settles.

import { test as base, expect } from '@playwright/test';

export { expect };

export const test = base.extend<{ faults: string[] }>({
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
      await use(faults);
      expect(faults).toEqual([]);
    },
    { auto: true },
  ],
});
