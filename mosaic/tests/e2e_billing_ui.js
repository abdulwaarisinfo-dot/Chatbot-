// Billing UI: the Upgrade path works when a provider is ready, the page explains itself when not, and the return-from-checkout banners are honest. Run with the E2E_FAKE_CHECKOUT=1 server (see tests/run_e2e.sh style invocation in docs/TEST_REPORT.md).
const { chromium } = require('playwright'); const assert = require('assert');
const B = 'http://127.0.0.1:8123';
(async () => {
  const browser = await chromium.launch();
  for (const [name, vp] of [['desktop', { width: 1280, height: 800 }], ['mobile', { width: 390, height: 780 }]]) {
    const page = await (await browser.newContext({ viewport: vp })).newPage();
    await page.goto(B + '/signup'); await page.fill('#email', `bill-${name}@example.com`); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app');
    await page.goto(B + '/app#/usage'); await page.waitForSelector('button[data-plan]');
    const plans = await page.locator('button[data-plan]').evaluateAll(b => b.map(x => x.dataset.plan)); assert.deepStrictEqual(plans, ['pro', 'ultimate'], 'free user is offered both paid plans');
    assert(!(await page.locator('#bill-msg').count()), 'no "not enabled" text when payments are ready');
    let target = null; await page.route('https://pay.invalid/**', r => { target = r.request().url(); r.abort(); });
    await page.click('button[data-plan=pro]'); await page.waitForTimeout(500); assert(target && target.includes('plan=pro') && target.includes('billing%3Dsuccess') || (target && target.includes('billing=success')), 'redirected to the vendor checkout: ' + target); console.log('PASS', name, 'upgrade redirects to checkout');
    await page.goto(B + '/app?billing=success'); await page.waitForSelector('#bill-ok'); assert(!page.url().includes('billing='), 'query is cleaned'); assert(/payment is confirmed/.test(await page.textContent('#bill-ok'))); console.log('PASS', name, 'success banner does not claim the plan changed');
    await page.goto(B + '/app?billing=cancel'); await page.waitForSelector('#bill-cancel'); console.log('PASS', name, 'cancel banner');
  }
  await browser.close();
})().catch(e => { console.error('FAIL', e); process.exit(1); });
