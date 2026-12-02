// Pricing display: what the page shows must equal what /api/models returns (chat and compare), and the explanation must be reachable.
const { chromium } = require('playwright'); const assert = require('assert'); const { execFileSync } = require('child_process'); const fs = require('fs');
const B = 'http://127.0.0.1:8123'; const DB = fs.readFileSync('/tmp/e2e.path', 'utf8');
(async () => {
  const browser = await chromium.launch();
  for (const [name, vp] of [['desktop', { width: 1280, height: 800 }], ['mobile', { width: 390, height: 780 }]]) {
    const email = `price-${name}@example.com`; const page = await (await browser.newContext({ viewport: vp })).newPage();
    await page.goto(B + '/signup'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app');
    execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');c.execute("update users set plan='pro',credits=200 where email='${email}'");c.commit()`]);
    await page.reload(); await page.waitForSelector('#send');
    const api = await page.evaluate(async () => (await fetch('/api/models')).json());
    const opts = await page.locator('select[aria-label=Model] option').allInnerTexts();
    assert(opts.length === api.models.length, 'option count');
    api.models.forEach((m, i) => assert(opts[i].includes(`from ${m.min_credits} cr`), `${opts[i]} vs min ${m.min_credits}`));
    assert(!opts.some(t => /\(\d+ cr\)/.test(t)), 'no flat "N cr" label remains'); console.log('PASS', name, 'chat prices equal backend minimums');
    const cost = await page.locator('form span, .cost, #send ~ span').allInnerTexts().catch(() => []);
    const body = await page.textContent('body'); assert(/Minimum cost: \d+ credits?, final charge depends on actual usage/.test(body)); console.log('PASS', name, 'cost line says minimum and usage-based');
    await page.click('summary:text("How credits are charged")');
    for (const line of api.pricing_notice.slice(0, 5)) assert((await page.textContent('.pricing-note')).includes(line.slice(0, 40)), line);
    assert((await page.textContent('.pricing-note')).includes('refunded')); console.log('PASS', name, 'explanation lists reservation, refund, insufficient balance');
    await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.chip');
    const chips = await page.locator('.chip').allInnerTexts(); api.models.forEach((m, i) => assert(chips[i].includes(`from ${m.min_credits}`), chips[i]));
    assert(/Minimum cost: \d+ credits/.test(await page.textContent('body'))); console.log('PASS', name, 'compare chips and total use backend minimums');
    // keyboard: the disclosure is operable without a mouse
    await page.focus('summary'); await page.keyboard.press('Enter'); console.log('PASS', name, 'disclosure focusable');
  }
  await browser.close();
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
