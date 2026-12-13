import { test, expect } from '@playwright/test';

for (const reverse of [false, true]) {
  test(`parallel graph labels stay separate (reverse=${reverse})`, async ({ page }) => {
    const doc = { id: 'a', title: 'Purchase', lifecycle_status: 'active', tags: [] };
    await page.route('**/app/auth/me', route => route.fulfill({ json: { authenticated: true } }));
    await page.route('**/sage_vaults', route => route.fulfill({ json: { vaults: [
      { id: 'one', name: 'One', lifecycle_states: [{ value: 'active', label: 'Active' }] },
    ] } }));
    await page.route('**/one/documents/a', route => route.fulfill({ json: doc }));
    await page.route('**/one/edge-types', route => route.fulfill({ json: { entries: [
      { edge_type: 'pays', origin: 'auxiliary', description: 'Pays invoice', writable: true, resolution_policy: 'none' },
    ] } }));
    await page.route('**/one/traverse', route => {
      const type = route.request().postDataJSON().edge_type;
      const back = reverse && type;
      return route.fulfill({ json: { nodes: [{
        document: { ...doc, id: 'b', title: 'Invoice' }, depth: 1,
        edge: { id: type || 'first', source_id: back ? 'b' : 'a', target_id: back ? 'a' : 'b', edge_type: type || 'pays' },
        edge_counts: type ? { historical: 1 } : { pays: 1, historical: 1 },
      }] } });
    });

    // Observe the real canvas transform. Distinct data IDs alone do not
    // guarantee distinct labels after layout and zoom.
    await page.addInitScript(() => {
      const proto = CanvasRenderingContext2D.prototype;
      const draw = proto.fillText;
      proto.fillText = function (text, x, y, ...args) {
        if (text === 'pays' || text === 'historical') {
          const metrics = this.measureText(text);
          const transform = this.getTransform();
          const left = x - metrics.actualBoundingBoxLeft;
          const right = x + metrics.actualBoundingBoxRight;
          const top = y - metrics.actualBoundingBoxAscent;
          const bottom = y + metrics.actualBoundingBoxDescent;
          const start = new DOMPoint(left, top).matrixTransform(transform);
          const end = new DOMPoint(right, bottom).matrixTransform(transform);
          this.canvas.dataset[text] = JSON.stringify([start.x, start.y, end.x, end.y]);
        }
        return draw.call(this, text, x, y, ...args);
      };
    });
    await page.goto('/documents/a/graph');
    const canvas = page.locator('canvas[data-pays][data-historical]');
    await expect(canvas).toHaveCount(1);
    const gap = await canvas.evaluate(el => {
      const [left, top, right, bottom] = JSON.parse(el.getAttribute('data-pays')!);
      const [x, y, u, v] = JSON.parse(el.getAttribute('data-historical')!);
      return Math.max(x - right, left - u, y - bottom, top - v);
    });
    expect(gap).toBeGreaterThan(0);
  });
}
