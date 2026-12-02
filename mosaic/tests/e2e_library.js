// Browser test: archive, unarchive, message search, JSON export, and the admin finance panel. Fake providers (tests/e2e_server.py).
// Run: python3 tests/e2e_server.py & node tests/e2e_library.js
const { chromium } = require('playwright'); const assert = require('assert'); const { execFileSync } = require('child_process'); const fs = require('fs');
const B = 'http://127.0.0.1:8123'; const DB = fs.readFileSync('/tmp/e2e.path', 'utf8');
const sql = q => execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');c.execute("""${q}""");c.commit()`]);
const pass = n => console.log('PASS', n);
(async () => {
  const browser = await chromium.launch(); const errors = [];
  for (const [name, vp] of [['desktop', { width: 1280, height: 800 }], ['mobile', { width: 390, height: 780 }]]) {
    const email = `lib-${name}@example.com`; const ctx = await browser.newContext({ viewport: vp, acceptDownloads: true }); const page = await ctx.newPage();
    page.on('console', m => { if (m.type() === 'error') errors.push(name + ': ' + m.text()); }); page.on('pageerror', e => errors.push(name + ' pageerror: ' + e.message));
    await page.goto(B + '/signup'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app'); await page.waitForSelector('#send');
    const open = async () => { const b = page.locator('button[aria-label="Open menu"]'); if (await b.isVisible() && !(await page.evaluate(() => document.getElementById('app').classList.contains('open')))) { await b.click(); await page.waitForTimeout(300); } };
    const send = async (text) => { await page.fill('textarea', text); await page.click('#send'); await page.waitForFunction(() => !document.querySelector('#send').disabled || true); await page.waitForFunction(t => document.body.innerText.includes('openai says'), null, { timeout: 15000 }); await page.waitForTimeout(400); };
    // two conversations with distinct user messages (titles come from the first message)
    await send('zebra crossing question');
    await page.evaluate(() => { location.hash = '#/chat'; }); await page.click('text=New chat').catch(() => {}); await page.reload(); await page.waitForSelector('#send');
    await send('quokka habitat question');
    const items = () => page.locator('.conv, .convrow, #convs > *').filter({ hasText: /question/i });
    await open(); await page.waitForFunction(() => /zebra/.test(document.querySelector('#convs').innerText) && /quokka/.test(document.querySelector('#convs').innerText));
    pass(name + ' two conversations listed');
    // message search: search for a word that is in an assistant reply / user message but NOT the title
    sql(`update conversations set title='Untitled A' where title like 'zebra%'`); await page.reload(); await page.waitForSelector('#search'); await open();
    await open(); await page.fill('#search', 'zebra'); await page.waitForFunction(() => /Untitled A/.test(document.querySelector('#convs').innerText) && !/quokka/.test(document.querySelector('#convs').innerText), null, { timeout: 5000 });
    pass(name + ' search finds a conversation by message text (title does not contain the term)');
    await open(); await page.fill('#search', 'nonexistentwordxyz'); await page.waitForFunction(() => /No matches/.test(document.body.innerText)); pass(name + ' search with no hits shows "No matches"');
    await open(); await page.fill('#search', ''); await page.waitForFunction(() => /Untitled A/.test(document.querySelector('#convs').innerText) && /quokka/.test(document.querySelector('#convs').innerText));
    // archive
    const row = page.locator('#convs .conv').filter({ hasText: 'Untitled A' }).first();
    await open(); await row.hover(); await row.locator('button[title="Archive"]').click();
    await page.waitForFunction(() => !/Untitled A/.test(document.querySelector('#convs').innerText)); assert(/quokka/.test(await page.locator('#convs').innerText())); pass(name + ' archive removes it from the active list only');
    await open(); await open(); await page.click('#archToggle'); await page.waitForFunction(() => /Untitled A/.test(document.querySelector('#convs').innerText) && !/quokka/.test(document.querySelector('#convs').innerText)); pass(name + ' archived view shows archived conversation');
    // search inside archive still works by message text
    await open(); await page.fill('#search', 'zebra'); await page.waitForFunction(() => /Untitled A/.test(document.querySelector('#convs').innerText)); await open(); await page.fill('#search', '');
    // unarchive
    const arow = page.locator('#convs .conv').filter({ hasText: 'Untitled A' }).first(); await open(); await arow.hover(); await arow.locator('button[title="Unarchive"]').click();
    await page.waitForFunction(() => !/Untitled A/.test(document.querySelector('#convs').innerText)); await open(); await page.click('#archToggle');
    await page.waitForFunction(() => /Untitled A/.test(document.querySelector('#convs').innerText) && /quokka/.test(document.querySelector('#convs').innerText)); pass(name + ' unarchive restores it to the active list');
    const state = execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');print(c.execute("select archived from conversations where title='Untitled A'").fetchone()[0])`]).toString().trim(); assert(state === '0', 'db archived=' + state); pass(name + ' database archived flag is 0 after unarchive');
    // export
    await page.goto(B + '/app#/settings'); await page.waitForSelector('text=Export my data');
    const [dl] = await Promise.all([page.waitForEvent('download'), page.click('text=Export my data')]);
    const file = `/tmp/export-${name}.json`; await dl.saveAs(file); const j = JSON.parse(fs.readFileSync(file, 'utf8'));
    assert(dl.suggestedFilename() === 'mosaic-export.json'); assert(JSON.stringify(j).includes('zebra crossing question') && JSON.stringify(j).includes('quokka habitat question'), 'messages missing from export');
    assert(!JSON.stringify(j).includes('password') , 'export leaks password field'); assert(!/lib-\w+@example.com.*hash/i.test(JSON.stringify(j)));
    pass(name + ' JSON export downloads, parses, contains both conversations, no password material');
    // admin finance panel
    if (name === 'desktop') {
      sql(`update users set role='admin' where email='${email}'`); await page.goto(B + '/app#/admin'); await page.reload(); await page.waitForSelector('#finance', { timeout: 8000 });
      const t = await page.locator('#finance').innerText();
      assert(/ESTIMATE/.test(t) && /MEASURED/.test(t) && /NOT RECORDED/.test(t), 'labels'); assert(/Actual revenue\s+Not recorded/.test(t), 'revenue must say not recorded'); assert(/Gross margin \(estimate\)\s+n\/a/.test(t));
      pass('admin finance panel shows MEASURED / ESTIMATE / NOT RECORDED labels and no invented revenue'); await page.screenshot({ path: '/tmp/shot-admin-finance.png', fullPage: true });
    }
    await ctx.close();
  }
  await browser.close();
  if (errors.length) { console.log('CONSOLE ERRORS:\n' + errors.join('\n')); process.exitCode = 1; }
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
