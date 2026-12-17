import { test, expect } from '@playwright/test';

for (const { names, reverse } of [
  { names: ['pays', 'historical'], reverse: false },
  { names: ['pays', 'historical'], reverse: true },
  { names: ['requires_payment_approval_from', 'has_purchasing_authority_for'], reverse: false },
  { names: ['pays', 'historical', 'covers', 'references'], reverse: false },
]) {
  test(`parallel graph labels stay separate (${names.join(', ')}, reverse=${reverse})`, async ({ page }) => {
    const doc = { id: 'a', title: 'Purchase', lifecycle_status: 'active', tags: [] };
    await page.route('**/app/auth/me', route => route.fulfill({ json: { authenticated: true } }));
    await page.route('**/sage_vaults', route => route.fulfill({ json: { vaults: [
      { id: 'one', name: 'One', lifecycle_states: [{ value: 'active', label: 'Active' }] },
    ] } }));
    await page.route('**/one/documents/a', route => route.fulfill({ json: doc }));
    await page.route('**/one/edge-types', route => route.fulfill({ json: { entries: [
      ...names.filter(name => name.includes('_') || name === 'pays').map(edge_type => ({
        edge_type, origin: 'auxiliary', description: 'Purchase relationship', writable: true, resolution_policy: 'none',
      })),
    ] } }));
    await page.route('**/one/traverse', route => {
      const type = route.request().postDataJSON().edge_type;
      const back = reverse && type;
      return route.fulfill({ json: { nodes: [{
        document: { ...doc, id: 'b', title: 'Invoice' }, depth: 1,
        edge: { id: type || 'first', source_id: back ? 'b' : 'a', target_id: back ? 'a' : 'b', edge_type: type || names[0] },
        edge_counts: Object.fromEntries((type ? [type] : names).map(name => [name, 1])),
      }] } });
    });

    // Prove that parallel names are absent from the canvas, then filter
    // down to a single arrow to verify the observer sees its painted label.
    await page.addInitScript(labels => {
      const proto = CanvasRenderingContext2D.prototype;
      const draw = proto.fillText;
      proto.fillText = function (text, x, y, ...args) {
        if (labels.includes(text)) this.canvas.dataset.relationship = text;
        if (text === 'Purchase') this.canvas.dataset.center = text;
        return draw.call(this, text, x, y, ...args);
      };
    }, names.map(name => name.replace(/_/g, ' ')));
    await page.goto('/documents/a/graph');
    const list = page.getByRole('list', { name: 'Parallel relationships' });
    const rows = list.getByRole('listitem');
    await expect(rows).toHaveText(names.map((name, i) => reverse && i
      ? `Invoice (b) → ${name} → Purchase (a)`
      : `Purchase (a) → ${name} → Invoice (b)`));
    const boxes = await rows.evaluateAll(items => items.map(item => item.getBoundingClientRect().toJSON()));
    for (const [i, box] of boxes.entries()) {
      expect(box.height).toBeGreaterThan(0);
      if (i) expect(box.top).toBeGreaterThanOrEqual(boxes[i - 1].bottom);
    }
    await expect(page.locator('canvas[data-center]')).toHaveCount(1);
    await expect(page.locator('canvas[data-relationship]')).toHaveCount(0);
    for (const name of names.slice(1)) await page.getByRole('checkbox', { name: new RegExp('^' + name) }).uncheck();
    await expect(list).toHaveCount(0);
    await expect(page.locator('canvas[data-relationship]')).toHaveAttribute('data-relationship', names[0].replace(/_/g, ' '));
  });
}
