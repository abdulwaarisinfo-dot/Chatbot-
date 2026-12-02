// Compare / synthesis / documents browser flow (Pro plan granted directly in the DB, as an admin would).
const { chromium } = require('playwright'); const assert = require('assert'); const { execFileSync } = require('child_process'); const fs = require('fs');
const B = 'http://127.0.0.1:8123'; const DB = fs.readFileSync('/tmp/e2e.path', 'utf8');
(async () => {
  const browser = await chromium.launch();
  for (const [name, vp] of [['desktop', { width: 1280, height: 800 }], ['mobile', { width: 390, height: 780 }]]) {
    const email = `cmp-${name}@example.com`; const page = await (await browser.newContext({ viewport: vp })).newPage();
    await page.goto(B + '/signup'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app');
    execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');c.execute("update users set plan='pro',credits=200 where email='${email}'");c.commit()`]);
    await page.reload(); await page.waitForSelector('#send');
    await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.chip');
    assert((await page.locator('.chip.on').count()) === 2);
    await page.click('.chip:not(.on)'); assert((await page.locator('.chip.on').count()) === 3);
    await page.fill('textarea', 'Compare these'); await page.click('#send');
    await page.waitForFunction(() => document.querySelectorAll('.pane .md p').length >= 3, null, { timeout: 15000 });
    const texts = await page.locator('.pane .md').allInnerTexts(); assert(texts.some(t => /openai says/.test(t)) && texts.some(t => /claude says/.test(t)) && texts.some(t => /gemini hi/.test(t)));
    console.log('PASS', name, 'three models streamed side by side');
    const cols = await page.evaluate(() => getComputedStyle(document.querySelector('.cmp')).gridTemplateColumns.split(' ').length);
    assert(name === 'desktop' ? cols === 3 : cols === 1); console.log('PASS', name, 'layout columns =', cols);
    await page.waitForSelector('text=Synthesize answers'); await page.screenshot({ path: `/tmp/shot-${name}-compare.png` });
    await page.click('.pane:nth-child(1) button[aria-label="Select as best response"]'); await page.waitForSelector('.pane.sel'); console.log('PASS', name, 'select best');
    await page.click('text=Synthesize answers'); await page.waitForSelector('text=AI-generated, not independently verified'); await page.waitForFunction(() => document.getElementById('credits').textContent.startsWith('191'), null, { timeout: 10000 });
    console.log('PASS', name, 'synthesis labelled as AI-generated');
    const bal = await page.textContent('#credits'); const exp = 200 - 3 - 3 - 2 - 1; assert(bal.startsWith(String(exp)), bal + ' vs ' + exp); console.log('PASS', name, 'credits exact:', bal);
    // docs
    await page.goto(B + '/app#/docs'); await page.waitForSelector('text=Upload document');
    fs.writeFileSync('/tmp/doc.txt', 'The launch is November 16. Pricing is nine dollars.');
    await page.setInputFiles('input[type=file]', '/tmp/doc.txt'); await page.waitForSelector('td:text("doc.txt")'); console.log('PASS', name, 'document upload + list');
    fs.writeFileSync('/tmp/bad.txt', Buffer.from([0x4d, 0x5a, 0, 0, 1, 2, 3]));
    await page.setInputFiles('input[type=file]', '/tmp/bad.txt'); await page.waitForSelector('.err:text("not allowed")'); console.log('PASS', name, 'executable rejected with clear message');
  }
  await browser.close();
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
