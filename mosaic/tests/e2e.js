// Browser end-to-end smoke test against tests/e2e_server.py (fake providers). Run: node tests/e2e.js
const { chromium } = require('playwright');
const assert = require('assert');
const B = 'http://127.0.0.1:8123';
(async () => {
  const browser = await chromium.launch();
  const results = [];
  const ok = (n) => { results.push(n); console.log('PASS', n); };
  const errors = [];
  for (const [name, vp] of [['desktop', { width: 1280, height: 800 }], ['tablet', { width: 820, height: 1100 }], ['mobile', { width: 390, height: 780 }]]) {
    const ctx = await browser.newContext({ viewport: vp }); const page = await ctx.newPage();
    let expect404 = false;
    page.on('console', m => { if (m.type() === 'error' && !(expect404 && /404/.test(m.text()))) errors.push(name + ': ' + m.text()); });
    page.on('pageerror', e => errors.push(name + ' pageerror: ' + e.message));
    // landing
    await page.goto(B + '/'); await page.waitForSelector('#plans .plan');
    assert((await page.locator('#plans .plan').count()) === 3); assert((await page.locator('#providers .chip').count()) >= 1);
    const ovf = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth); assert(ovf <= 0, name + ' landing overflow ' + ovf);
    await page.screenshot({ path: `/tmp/shot-${name}-landing.png` }); ok(name + ' landing renders, no overflow');
    // signup
    await page.goto(B + '/signup'); await page.fill('#email', `${name}@example.com`); await page.fill('#password', 'correct-horse-battery'); await page.click('#go');
    await page.waitForURL('**/app'); await page.waitForSelector('#send'); ok(name + ' signup -> app');
    // chat streaming
    await page.fill('textarea', 'Hello there'); await page.click('#send');
    await page.waitForSelector('.msg:not(.user) .md p'); await page.waitForFunction(() => /openai says: hello/.test(document.body.innerText)); ok(name + ' streamed chat response');
    await page.waitForFunction(() => /^27 credits left/.test(document.getElementById('credits').textContent), null, { timeout: 8000 }); // waits for the settled balance; the old pattern matched the pre-chat balance too
    assert((await page.textContent('#credits')).startsWith('27')); ok(name + ' credits deducted 30->27');
    if (name === 'mobile') { const o = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth); assert(o <= 0, 'app overflow ' + o); await page.click('.topbar .only-m'); await page.waitForSelector('.app.open'); await page.screenshot({ path: '/tmp/shot-mobile-sidebar.png' }); await page.click('#scrim', { position: { x: 360, y: 300 } }); await page.waitForTimeout(400); assert(!(await page.evaluate(() => document.getElementById('app').classList.contains('open')))); ok('mobile sidebar opens/closes, no overflow'); }
    await page.screenshot({ path: `/tmp/shot-${name}-chat.png` });
    // compare gated on free
    await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.toast'); ok(name + ' compare gated for free plan');
    // reload persists
    await page.reload(); await page.waitForSelector('.conv'); assert((await page.locator('.conv').count()) === 1); ok(name + ' conversation persisted in sidebar');
    // usage page
    await page.goto(B + '/app#/usage'); await page.waitForSelector('.tbl'); await page.screenshot({ path: `/tmp/shot-${name}-usage.png` }); ok(name + ' usage page');
    // 404
    expect404 = true; const r = await page.goto(B + '/does-not-exist'); expect404 = false; assert(r.status() === 404); ok(name + ' custom 404');
    await ctx.close();
  }
  // compare flow (pro) - upgrade via direct DB is not possible from browser; use admin-less path: skipped here, covered by pytest.
  await browser.close();
  if (errors.length) { console.log('CONSOLE ERRORS:\n' + errors.join('\n')); process.exitCode = 1; }
  console.log(results.length + ' browser checks passed');
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
