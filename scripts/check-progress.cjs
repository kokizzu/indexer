// Requires Playwright and Chrome. Run against a running Indexer after svelte-build.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');

async function check() {
  const browser = await chromium.launch({ channel: 'chrome' });
  try {
    const page = await browser.newPage();
    await page.addInitScript(() => localStorage.setItem('indexer.activeTab', 'indexer'));
    let index = 0;
    const mounts = [1, 3, 9, 2].map((count, i) => ({
      mountPoint: '/disk' + i,
      roots: Array.from({ length: count }, () => ({
        path: '/disk' + i + '/' + 'x'.repeat(50) + '/' + ++index, progressPct: 42
      }))
    }));
    await page.route('**/api/status*', route => route.fulfill({ json: { mounts } }));
    await page.goto(process.env.INDEXER_URL || 'http://127.0.0.1:18080');
    await page.locator('.rootCard').last().waitFor({ timeout: 5000 });
    for (const [width, columns] of [[1440, 4], [820, 2], [390, 1]]) {
      await page.setViewportSize({ width, height: 900 });
      const cards = await page.locator('.mountCard, .rootCard').evaluateAll(nodes =>
        nodes.map(node => ({
          type: node.className, x: node.offsetLeft, y: node.offsetTop,
          right: node.getBoundingClientRect().right, overflow: node.scrollWidth > node.clientWidth
        })));
      assert.equal(cards.length, 19);
      assert.equal(new Set(cards.map(card => card.x)).size, columns);
      for (const [i, card] of cards.entries()) {
        assert.equal(card.type, i < 4 ? 'mountCard' : 'rootCard');
        assert.equal(card.x, cards[i % columns].x);
        assert.equal(card.y, cards[i - i % columns].y);
        if (i && i % columns === 0) assert.ok(card.y > cards[i - 1].y);
        assert.ok(card.right <= width && !card.overflow);
      }
      console.log(width, columns, 'columns, 4 summaries and 15 roots');
    }
  } finally {
    await browser.close();
  }
}
check().catch(error => { console.error(error); process.exitCode = 1; });
