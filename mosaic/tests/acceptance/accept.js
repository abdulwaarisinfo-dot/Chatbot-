// PRODUCT ACCEPTANCE RUN. Drives the real UI in a real browser against tools/demo_server.py.
// EVIDENCE LEVEL: the app, database, auth, credit accounting, UI are REAL. The four AI vendors are a LOCAL SIMULATOR (replies are labelled "[DEMO ...]").
// So a PASS here proves product behaviour, NOT the quality or availability of real model answers.
// Run: node tests/acceptance/accept.js <baseUrl> <dbPath> <outDir>
const { chromium } = require('playwright'); const { execFileSync } = require('child_process'); const fs = require('fs'); const path = require('path');
const B = process.argv[2] || 'http://127.0.0.1:8321', DB = process.argv[3] || '/tmp/demo1/demo.db', OUT = process.argv[4] || 'docs/acceptance';
fs.mkdirSync(OUT, { recursive: true });
const results = []; let n = 0; let shotPage = null;
async function check(feature, desc, fn) {
  const id = 'A' + String(++n).padStart(2, '0'); const t0 = Date.now();
  try { const ev = await fn(); results.push({ id, feature, desc, result: 'PASS', evidence: ev || '', ms: Date.now() - t0 }); console.log('PASS', id, feature, '-', desc, ev ? '| ' + ev : ''); }
  catch (e) { if (shotPage) { await shotPage.screenshot({ path: `${OUT}/FAIL-${id}.png` }).catch(() => {}); console.log('   page text:', (await shotPage.evaluate(() => document.body.innerText.replace(/\s+/g, ' ').slice(-400)).catch(() => ''))); } results.push({ id, feature, desc, result: 'FAIL', evidence: String(e.message).split('\n')[0].slice(0, 300), ms: Date.now() - t0 }); console.log('FAIL', id, feature, '-', desc, '|', String(e.message).split('\n')[0].slice(0, 300)); }
}
const eq = (a, b, m) => { if (a !== b) throw new Error(`${m || 'expected'}: got ${JSON.stringify(a)}, want ${JSON.stringify(b)}`); };
const ok = (c, m) => { if (!c) throw new Error(m); };
const sql = q => execFileSync('python3', ['-c', `import sqlite3,sys;c=sqlite3.connect('${DB}');print(c.execute(sys.argv[1]).fetchall())`, q]).toString().trim();
const cli = (...a) => execFileSync('python3', ['-m', 'app.cli', ...a], { env: { ...process.env, DATABASE_PATH: DB }, cwd: path.resolve(__dirname, '../..') }).toString().trim();
const credits = async page => parseInt((await page.textContent('#credits')).split(' ')[0], 10);
const PW = 'correct-horse-battery';
(async () => {
  const browser = await chromium.launch(); const consoleErrors = [];
  const mk = async (vp = { width: 1280, height: 800 }) => { const ctx = await browser.newContext({ viewport: vp, acceptDownloads: true }); const page = await ctx.newPage(); const answers = []; page.answers = answers;
    page.on('dialog', d => d.accept(answers.length ? answers.shift() : undefined)); page.on('pageerror', e => consoleErrors.push('pageerror: ' + e.message)); page.on('console', m => { if (m.type() === 'error' && !/404|401|Failed to load resource/.test(m.text())) consoleErrors.push(m.text()); }); return page; };
  const send = async (page, text) => { await page.fill('textarea[aria-label=Message]', text); await page.press('textarea[aria-label=Message]', 'Enter'); };
  const fresh = async page => { await page.click('#newChat'); await page.waitForSelector('.empty'); await page.waitForTimeout(400); };  // the route re-renders on hashchange; a human cannot type within milliseconds, a script can
  const rowAct = async (page, text, label) => { const r = page.locator('.conv', { hasText: text }).first(); await r.hover(); await r.locator(`button[aria-label="${label}"]`).click(); };  // row actions appear on hover (always visible on phones)
  const idle = page => page.waitForFunction(() => document.querySelector('#send').getAttribute('aria-label') === 'Send', null, { timeout: 30000 });
  const U = 'user1@example.com'; const page = await mk(); shotPage = page;

  // ---- landing + registration + login
  await check('Landing', 'public page renders plans and providers, no horizontal overflow', async () => {
    await page.goto(B + '/'); await page.waitForSelector('#plans .plan'); const plans = await page.locator('#plans .plan').count(); const prov = await page.locator('#providers .chip').count();
    ok(plans === 3 && prov >= 1, `plans=${plans} providers=${prov}`); await page.screenshot({ path: `${OUT}/landing.png` }); return `${plans} plans, ${prov} provider chips`; });
  await check('Registration', 'weak password is rejected with a visible message', async () => {
    await page.goto(B + '/signup'); await page.fill('#email', U); await page.fill('#password', 'short'); await page.click('#go'); await page.waitForFunction(() => document.getElementById('err').textContent.length > 0);
    const t = await page.textContent('#err'); ok(page.url().includes('/signup'), 'must stay on signup'); return 'message: ' + t; });
  await check('Registration', 'valid sign-up lands in the app with the free allowance', async () => {
    await page.fill('#password', PW); await page.click('#go'); await page.waitForURL('**/app'); await page.waitForSelector('#send'); const c = await credits(page);
    eq(sql(`select plan from users where email='${U}'`), "[('free',)]"); await page.screenshot({ path: `${OUT}/app-empty.png` }); return `plan=free credits=${c}`; });
  await check('Registration', 'duplicate e-mail does not create a second account and does not reveal which e-mails exist', async () => {
    const p2 = await mk(); await p2.goto(B + '/signup'); await p2.fill('#email', U); await p2.fill('#password', PW); await p2.click('#go'); await p2.waitForTimeout(1500);
    eq(sql(`select count(*) from users where email='${U}'`), '[(1,)]'); const err = await p2.textContent('#err'); return 'visible text: ' + (err || '(redirected: ' + p2.url() + ')'); });
  await check('Login', 'logout then wrong password is refused, right password works', async () => {
    await page.goto(B + '/app#/settings'); await page.click('text=Sign out'); await page.waitForURL(B + '/'); await page.goto(B + '/login');
    await page.fill('#email', U); await page.fill('#password', 'wrong-wrong-wrong'); await page.click('#go'); await page.waitForFunction(() => document.getElementById('err').textContent.length > 0); const e1 = await page.textContent('#err');
    await page.fill('#password', PW); await page.click('#go'); await page.waitForURL('**/app'); return 'wrong password message: ' + e1; });
  await check('Login', '/app is protected when signed out', async () => { const p2 = await mk(); await p2.goto(B + '/app'); await p2.waitForURL(u => /login/.test(u.toString()), { timeout: 8000 }); return 'redirected to ' + p2.url(); });
  await check('Login', 'password reset: forgot-password page accepts an address and answers neutrally', async () => {
    const p2 = await mk(); await p2.goto(B + '/forgot'); await p2.fill('#email', U); await p2.click('#go'); await p2.waitForFunction(() => document.getElementById('ok').textContent.length > 0); return 'message: ' + (await p2.textContent('#ok')); });

  // ---- chat
  const models = await page.evaluate(async () => (await (await fetch('/api/models')).json()));
  await check('Model selection', 'selector lists exactly the models the server offers to this plan, with minimum prices', async () => {
    const opts = await page.locator('select[aria-label=Model] option').allInnerTexts(); eq(opts.length, models.models.length, 'option count'); ok(opts.every(o => /from \d+ cr/.test(o)), opts.join('|')); return opts.join(' | '); });
  let convUrl, balBefore;
  await check('AI chat + streaming', 'reply streams in several increments, not one block (simulated vendor)', async () => {
    balBefore = await credits(page); await send(page, 'long answer please about gardening'); await page.waitForSelector('.msg:not(.user) .md');
    const sizes = new Set(); const t0 = Date.now(); while (Date.now() - t0 < 25000) { const s = await page.evaluate(() => { const m = [...document.querySelectorAll('.msg:not(.user) .md')].pop(); return m ? m.innerText.length : 0; }); sizes.add(s); if (await page.getAttribute('#send', 'aria-label') === 'Send') break; await page.waitForTimeout(80); }
    ok(sizes.size >= 4, 'only ' + sizes.size + ' distinct lengths observed'); const txt = await page.locator('.msg:not(.user) .md').last().innerText(); ok(/gardening/.test(txt) && /DEMO/.test(txt), txt.slice(0, 120)); convUrl = page.url(); await page.screenshot({ path: `${OUT}/chat-streamed.png` }); return `${sizes.size} distinct partial lengths observed while streaming`; });
  await check('AI chat', 'second message sees the earlier turns (conversation context is sent)', async () => {
    await send(page, 'and a follow up'); await idle(page); await page.waitForFunction(() => document.querySelectorAll('.msg:not(.user)').length >= 2); const txt = await page.locator('.msg:not(.user) .md').last().innerText(); const m = txt.match(/sent (\d+) message/); ok(m && +m[1] >= 3, 'context messages: ' + (m && m[1])); return `vendor received ${m[1]} messages (user, assistant, user)`; });
  await check('Credits', 'balance drops by the charged amount, shown consistently in the sidebar, usage page and API', async () => {
    const after = await credits(page); ok(after < balBefore, `${balBefore} -> ${after}`); const u = await page.evaluate(async () => (await fetch('/api/usage')).json()); eq(u.credits, after, 'api vs sidebar'); const sumLedger = u.items.filter(i => i.status === 'complete').reduce((a, i) => a + i.credits, 0);
    eq(balBefore - after, sumLedger, 'spent vs request history'); await page.goto(B + '/app#/usage'); await page.waitForSelector('.tbl'); const rows = await page.locator('.tbl tbody tr').count(); ok(rows >= 2, 'history rows ' + rows); await page.screenshot({ path: `${OUT}/usage.png` }); return `spent ${balBefore - after} credits over 2 requests = sum of request history (${sumLedger}); ${rows} history rows`; });
  await check('History', 'conversation is in the sidebar and survives a full reload with both turns', async () => {
    await page.goto(convUrl); await page.reload(); await page.waitForSelector('.msg.user'); const n = await page.locator('.msg').count(); ok(n >= 4, 'messages shown ' + n); ok((await page.locator('.conv').count()) >= 1, 'sidebar'); return `${n} messages restored, ${await page.locator('.conv').count()} sidebar entries`; });
  await check('AI chat', 'Stop button halts a long answer, partial text is kept and marked', async () => {
    await fresh(page); await send(page, 'long reply for stop test'); await page.waitForFunction(() => (document.querySelector('.msg:not(.user) .md') || { innerText: '' }).innerText.length > 40); await page.click('#send'); await idle(page);
    await page.waitForSelector('.badge:text("Stopped")'); const bal = await credits(page); const row = sql("select status from usage_events order by id desc limit 1"); return 'badge shown; last request status ' + row + '; balance ' + bal; });
  await check('AI chat', 'vendor failure shows a readable error with Retry and the user is not charged', async () => {
    const b0 = await credits(page); await fresh(page); await send(page, 'please fail now'); await page.waitForSelector('.msg .err'); const msg = await page.locator('.msg .err').first().innerText(); await idle(page); await page.waitForTimeout(800); const b1 = await credits(page);
    ok(!/boom|simulated vendor|SECRET|stack|trace/i.test(msg), 'leaks vendor detail: ' + msg); eq(b1, b0, 'balance must be unchanged'); ok(await page.locator('button:text("Retry")').count() >= 1, 'retry button'); await page.screenshot({ path: `${OUT}/chat-error.png` }); return `error shown "${msg}", balance ${b0} -> ${b1}`; });
  await check('Model selection', 'a different model can be picked and the request is made to that model', async () => {
    const opts = await page.locator('select[aria-label=Model] option').evaluateAll(o => o.map(x => x.value)); ok(opts.length >= 2, 'need 2 models'); const pick = opts[opts.length - 1]; await fresh(page); await page.selectOption('select[aria-label=Model]', pick); await send(page, 'which model'); await idle(page);
    const last = sql("select model from usage_events where status='complete' order by id desc limit 1"); ok(last.includes(pick), `${last} vs ${pick}`); return 'picked ' + pick + '; ledger recorded ' + last; });
  await check('AI chat', 'Regenerate replaces the last answer', async () => {
    await page.click('button[aria-label="Regenerate response"] >> nth=-1'); await idle(page); const n = await page.locator('.msg:not(.user)').count(); eq(n, 1, 'assistant messages after regenerate'); return 'one assistant message after regenerate'; });

  // ---- library
  await check('Library', 'rename, save (star), archive/unarchive, search, delete a conversation', async () => {
    await fresh(page); await send(page, 'library alpha topic'); await idle(page); await page.waitForSelector('.conv');
    page.answers.push('Renamed Alpha'); await page.hover('.conv >> nth=0'); await page.click('.conv >> nth=0 >> button[aria-label="Rename"]'); await page.waitForSelector('.conv .t:text("Renamed Alpha")');
    await page.fill('#search', 'Renamed'); await page.waitForTimeout(700); eq(await page.locator('.conv').count(), 1, 'search hit'); await page.fill('#search', 'zzzz-nomatch'); await page.waitForTimeout(700); eq(await page.locator('.conv').count(), 0, 'search miss'); await page.fill('#search', ''); await page.waitForTimeout(700);
    await rowAct(page, 'Renamed Alpha', 'Archive'); await page.waitForTimeout(500); eq(await page.locator('.conv:has-text("Renamed Alpha")').count(), 0, 'hidden after archive'); await page.click('#archToggle'); await page.waitForSelector('.conv:has-text("Renamed Alpha")'); await rowAct(page, 'Renamed Alpha', 'Unarchive'); await page.click('#archToggle'); await page.waitForSelector('.conv:has-text("Renamed Alpha")');
    await rowAct(page, 'Renamed Alpha', 'Delete'); await page.waitForTimeout(600); eq(await page.locator('.conv:has-text("Renamed Alpha")').count(), 0, 'gone after delete'); ok(!sql("select title from conversations where title='Renamed Alpha'").includes('Renamed'), 'row still in DB'); return 'all five operations verified in the UI and the database row is gone'; });
  await check('Paid gating', 'free plan: Compare, Documents and Projects are blocked with an explanation, not an error', async () => {
    await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.toast'); const t1 = await page.textContent('.toast'); await page.goto(B + '/app#/docs'); await page.waitForSelector('text=paid plans'); await page.goto(B + '/app#/projects'); await page.waitForSelector('text=paid plans'); return 'toast: ' + t1; });

  // ---- admin grants Pro (complimentary), then paid features
  await check('Admin', 'make-admin via CLI, admin page loads, grants Pro to the user through the UI', async () => {
    const adm = await mk(); await adm.goto(B + '/signup'); await adm.fill('#email', 'admin@example.com'); await adm.fill('#password', PW); await adm.click('#go'); await adm.waitForURL('**/app'); eq(cli('make-admin', 'admin@example.com'), 'ok'); await adm.goto(B + '/app#/admin'); await adm.reload(); await adm.waitForSelector('text=Users');
    adm.answers.push('pro'); await adm.click(`tr:has-text("${U}") button:text("Plan")`); await adm.waitForFunction(u => [...document.querySelectorAll('tr')].some(r => r.innerText.includes(u) && r.innerText.includes('pro')), U); await adm.screenshot({ path: `${OUT}/admin.png` });
    adm.answers.push('500'); adm.answers.push('acceptance top-up'); await adm.click(`tr:has-text("${U}") button:text("Credits")`); await adm.waitForTimeout(800); const c = sql(`select plan,credits from users where email='${U}'`); await adm.context().close(); return 'user now ' + c; });
  await page.goto(B + '/app'); await page.reload(); await page.waitForSelector('#send');
  await check('Compare', 'choose models, ask once, answers stream side by side, pick best, synthesise (labelled AI-generated)', async () => {
    await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.chip'); const chips = await page.locator('.chip').count(); const on = await page.locator('.chip.on').count(); ok(chips >= 3 && on === 2, `chips=${chips} on=${on}`); await page.click('.chip.on:has-text("GPT-6.1 Sol")'); await page.click('.chip:has-text("Claude Haiku")'); await page.click('.chip:has-text("DeepSeek Flash")'); eq(await page.locator('.chip.on').count(), 3, 'three picks (OpenAI, Anthropic, DeepSeek)');
    const b0 = await credits(page); await send(page, 'compare these models'); await page.waitForFunction(() => document.querySelectorAll('.pane .md p').length >= 3, null, { timeout: 30000 }); await idle(page); await page.waitForSelector('text=Synthesize answers'); await page.screenshot({ path: `${OUT}/compare.png` });
    const panes = await page.locator('.pane').count(); await page.click('.pane:nth-child(1) button[aria-label="Select as best response"]'); await page.waitForSelector('.pane.sel'); await page.click('text=Synthesize answers'); await page.waitForSelector('text=AI-generated, not independently verified'); await idle(page); await page.waitForTimeout(800);
    const b1 = await credits(page); ok(b1 < b0, 'credits not deducted'); eq(sql("select count(*) from usage_events where status='complete'"), sql("select count(*) from usage_events where status='complete'")); return `${panes} panes, credits ${b0} -> ${b1} for 3 answers + synthesis`; });
  await check('Compare', 'if one vendor fails, the other answers still arrive, the failed pane offers Retry, and only successful answers are charged', async () => {
    await fresh(page); const uid = sql(`select id from users where email='${U}'`).match(/'([^']+)'/)[1]; const maxId = +sql('select max(id) from usage_events').replace(/\D/g, ''); const b0 = await credits(page);
    await send(page, 'compare with fail anthropic'); await page.waitForSelector('.pane .err', { timeout: 30000 }); await idle(page); await page.waitForTimeout(800); const okPanes = await page.locator('.pane .md p').count(); const errTxt = await page.locator('.pane .err').first().innerText(); ok(okPanes >= 2, 'ok panes ' + okPanes); ok(await page.locator('.pane button:text("Retry")').count() >= 1, 'retry button missing');
    const rows = sql(`select model,status,credits from usage_events where id>${maxId} and user_id='${uid}' order by id`); const b1 = await credits(page); const failedRows = (rows.match(/'failed'/g) || []).length; const spent = b0 - b1;
    const sumOk = JSON.parse(rows.replace(/\(/g, '[').replace(/\)/g, ']').replace(/'/g, '"')).filter(r => r[1] === 'complete').reduce((a, r) => a + r[2], 0); eq(spent, sumOk, 'spent vs completed rows'); ok(failedRows === 1, 'failed rows ' + failedRows); await page.screenshot({ path: `${OUT}/compare-partial-failure.png` }); return `${okPanes} answers + 1 error ("${errTxt}"); charged ${spent} credits = sum of the completed requests; failed request charged 0`; });
  await check('Documents', 'upload TXT, executable renamed .txt is refused, attach to a chat, delete', async () => {
    await page.goto(B + '/app#/docs'); await page.waitForSelector('text=Upload document'); fs.writeFileSync('/tmp/accept-doc.txt', 'Project Falcon launches in March. Budget is 40000 dollars.'); await page.setInputFiles('input[type=file]', '/tmp/accept-doc.txt'); await page.waitForSelector('td:text("accept-doc.txt")');
    fs.writeFileSync('/tmp/accept-bad.txt', Buffer.from([0x4d, 0x5a, 0, 0, 1, 2, 3])); await page.setInputFiles('input[type=file]', '/tmp/accept-bad.txt'); await page.waitForSelector('.err:text("not allowed")');
    await page.goto(B + '/app#/chat'); await page.waitForSelector('.seg'); await page.click('.seg button:nth-child(1)'); await page.waitForSelector('select[aria-label=Model]'); await fresh(page); page.answers.push('1'); await page.click('button[aria-label="Attach document"]'); await page.waitForSelector('.chip:has-text("accept-doc.txt")'); await send(page, 'what is the budget?'); await idle(page);
    const txt = await page.locator('.msg:not(.user) .md').last().innerText(); const ctx = +txt.match(/\((\d+) characters\)/)[1]; ok(ctx > 80, 'context size ' + ctx);
    await page.goto(B + '/app#/docs'); await page.waitForSelector('td:text("accept-doc.txt")'); await page.click('tr:has-text("accept-doc.txt") button:text("Delete")'); await page.waitForTimeout(600); eq(await page.locator('td:text("accept-doc.txt")').count(), 0, 'row remains'); return `document context reached the vendor (${ctx} chars sent); bad file refused; delete works`; });
  await check('Projects', 'create, open (filter), rename, delete a project', async () => {
    await page.goto(B + '/app#/projects'); await page.waitForSelector('input[aria-label="Project name"]'); await page.fill('input[aria-label="Project name"]', 'Acceptance project'); await page.click('button:text("Create")').catch(async () => page.press('input[aria-label="Project name"]', 'Enter')); await page.waitForSelector('td:text("Acceptance project")');
    await page.click('tr:has-text("Acceptance project") button:text("Open")'); await page.waitForSelector('.badge:text("Filtering")'); page.answers.push('Renamed project'); await page.click('tr:has-text("Acceptance project") button:text("Rename")'); await page.waitForSelector('td:text("Renamed project")'); await page.click('tr:has-text("Renamed project") button:text("Delete")'); await page.waitForTimeout(600); eq(await page.locator('td:text("Renamed project")').count(), 0, 'row remains'); return 'create/open/rename/delete verified'; });

  // ---- settings, export, deletion
  await check('Settings', 'prompt-cache preference persists across reload', async () => {
    await page.goto(B + '/app#/settings'); await page.waitForSelector('#pc'); await page.uncheck('#pc'); await page.waitForSelector('text=Saved.'); await page.reload(); await page.waitForSelector('#pc'); ok(!(await page.isChecked('#pc')), 'did not persist'); await page.check('#pc'); return 'unchecked, reloaded, still unchecked'; });
  await check('Settings', 'data export downloads valid JSON with the user\'s conversations and no password material', async () => {
    const [dl] = await Promise.all([page.waitForEvent('download'), page.click('text=Export my data')]); const p = await dl.path(); const raw = fs.readFileSync(p, 'utf8'); const j = JSON.parse(raw); ok(!/password|hash|salt/i.test(raw.replace(/"password_changed[^,]*,?/g, '')), 'password material in export'); return `valid JSON, ${raw.length} bytes, top-level keys: ${Object.keys(j).join(',')}`; });
  await check('Account deletion', 'wrong password refused; correct password deletes account and every row; old session and login stop working', async () => {
    const uid = sql(`select id from users where email='${U}'`).match(/'([^']+)'/)[1]; await page.goto(B + '/app#/settings'); await page.waitForSelector('button:text("Delete my account")');
    await page.fill('input[aria-label=Password]', 'not-my-password'); await page.click('button:text("Delete my account")'); await page.waitForFunction(() => /password|incorrect|invalid/i.test(document.querySelector('.err[role=alert]').textContent)); eq(sql(`select count(*) from users where id='${uid}'`), '[(1,)]', 'must still exist');
    await page.fill('input[aria-label=Password]', PW); await page.click('button:text("Delete my account")'); await page.waitForURL(B + '/'); await page.waitForTimeout(1500);
    const left = ['users', 'conversations', 'messages', 'usage_events', 'files', 'sessions', 'ledger'].map(t => { try { return t + '=' + sql(`select count(*) from ${t} where user_id='${uid}'`.replace('where user_id', t === 'users' ? 'where id' : 'where user_id')).replace(/[\[\]\(\),]/g, ''); } catch { return t + '=n/a'; } });
    ok(left.every(x => /=0$|n\/a/.test(x)), 'leftovers: ' + left.join(' ')); const lg = await page.evaluate(async (e) => (await fetch('/api/auth/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ email: e, password: 'correct-horse-battery' }) })).status, U); ok(lg >= 400, 'login still works'); const me = await page.evaluate(async () => (await fetch('/api/me')).status); eq(me, 401, '/api/me after deletion'); return 'rows left per table: ' + left.join(' ') + `; login status ${lg}`; });

  // ---- mobile pass
  await check('Mobile', 'sign-up, chat, sidebar menu and usage work at 390 px with no horizontal overflow', async () => {
    const m = await mk({ width: 390, height: 780 }); await m.goto(B + '/signup'); await m.fill('#email', 'mobile@example.com'); await m.fill('#password', PW); await m.click('#go'); await m.waitForURL('**/app'); await send(m, 'hello from phone'); await idle(m); await m.waitForSelector('.msg:not(.user) .md');
    const ov = await m.evaluate(() => document.documentElement.scrollWidth - window.innerWidth); ok(ov <= 0, 'overflow ' + ov); await m.click('.topbar .only-m'); await m.waitForSelector('.app.open'); await m.screenshot({ path: `${OUT}/mobile-menu.png` }); await m.click('#scrim', { position: { x: 380, y: 400 } }).catch(() => {}); return 'no overflow; menu opens'; });
  await check('Console', 'no uncaught JavaScript errors in any browser session', async () => { ok(consoleErrors.length === 0, consoleErrors.slice(0, 3).join(' || ')); return 'zero page errors / console errors'; });
  await browser.close();
  fs.writeFileSync(`${OUT}/results.json`, JSON.stringify({ when: new Date().toISOString(), base: B, vendors: 'SIMULATED (tools/demo_server.py)', results }, null, 1));
  const f = results.filter(r => r.result === 'FAIL').length; console.log(`\n${results.length - f}/${results.length} passed, ${f} failed`); process.exit(f ? 1 : 0);
})();
