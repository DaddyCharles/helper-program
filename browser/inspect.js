const { chromium } = require('patchright');
(async () => {
  const browser = await chromium.connectOverCDP('http://127.0.0.1:9222');
  const pages = browser.contexts()[0].pages();
  const page = pages.find(function(p) { return p.url().includes('claude.ai'); });
  if (!page) { console.log('no claude.ai page'); process.exit(0); }
  console.log('URL:', page.url());
  const candidates = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll('[data-testid], [class*="message"], [class*="claude"], [class*="assistant"]').forEach(el => {
      const text = (el.innerText || '').trim().slice(0, 60);
      if (text.length > 3 && text.length < 200) {
        out.push({ tag: el.tagName, testid: el.getAttribute('data-testid'), cls: (el.className || '').toString().slice(0, 80), text });
      }
    });
    return out.slice(0, 15);
  });
  console.log(JSON.stringify(candidates, null, 2));
  process.exit(0);
})();
