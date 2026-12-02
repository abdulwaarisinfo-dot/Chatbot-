// Automated accessibility audit (no axe available offline, so these are explicit WCAG 2.1 AA-oriented checks we wrote):
// lang/title/h1, accessible names for controls and links, contrast >= 4.5:1 (3:1 large), visible focus, keyboard reachability,
// live regions for errors/status, no horizontal scroll at 390px, target size >= 24px. It does NOT replace a manual screen-reader pass.
const { chromium } = require('playwright'); const { execFileSync } = require('child_process'); const fs = require('fs');
const B = 'http://127.0.0.1:8123'; const DB = fs.readFileSync('/tmp/e2e.path', 'utf8');
const problems = []; const note = (p, k, m) => problems.push(`${p} :: ${k} :: ${m}`);

async function audit(page, name) {
  const r = await page.evaluate(() => {
    const out = [];
    const vis = e => { const s = getComputedStyle(e), b = e.getBoundingClientRect(); return s.visibility !== 'hidden' && s.display !== 'none' && b.width > 0 && b.height > 0 && s.opacity !== '0'; };
    const nameOf = e => (e.getAttribute('aria-label') || '').trim() || (e.getAttribute('aria-labelledby') ? [...e.getAttribute('aria-labelledby').split(' ')].map(i => (document.getElementById(i) || {}).textContent || '').join(' ').trim() : '') ||
      (e.labels && e.labels.length ? [...e.labels].map(l => l.textContent).join(' ').trim() : '') || (e.textContent || '').trim() || (e.getAttribute('title') || '').trim() || (e.getAttribute('placeholder') || '').trim() && '';
    if (document.documentElement.lang !== 'en') out.push(['lang', 'html lang missing']);
    if (!document.title.trim()) out.push(['title', 'empty <title>']);
    if (!document.querySelector('h1,h2')) out.push(['heading', 'no h1/h2 on page']);
    document.querySelectorAll('input:not([type=hidden]),select,textarea').forEach(e => { if (vis(e) && !nameOf(e)) out.push(['control-name', e.outerHTML.slice(0, 90)]); });
    document.querySelectorAll('button,[role=button]').forEach(e => { if (vis(e) && !nameOf(e)) out.push(['button-name', e.outerHTML.slice(0, 90)]); });
    document.querySelectorAll('a[href]').forEach(e => { if (vis(e) && !nameOf(e)) out.push(['link-name', e.outerHTML.slice(0, 90)]); });
    document.querySelectorAll('img').forEach(e => { if (vis(e) && !e.hasAttribute('alt')) out.push(['img-alt', e.outerHTML.slice(0, 90)]); });
    document.querySelectorAll('[role=alert],[role=status],[aria-live]').forEach(() => {});
    const ids = {}; document.querySelectorAll('[id]').forEach(e => { ids[e.id] = (ids[e.id] || 0) + 1; }); Object.entries(ids).filter(([, n]) => n > 1).forEach(([i]) => out.push(['dup-id', i]));
    // contrast
    const parse = c => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return null; const p = m[1].split(',').map(x => parseFloat(x)); return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 }; };
    const over = (f, b) => ({ r: f.r * f.a + b.r * (1 - f.a), g: f.g * f.a + b.g * (1 - f.a), b: f.b * f.a + b.b * (1 - f.a), a: 1 });
    const lum = c => { const f = v => { v /= 255; return v <= .03928 ? v / 12.92 : Math.pow((v + .055) / 1.055, 2.4); }; return .2126 * f(c.r) + .7152 * f(c.g) + .0722 * f(c.b); };
    const bgOf = e => { const stack = []; for (let n = e; n; n = n.parentElement) { const c = parse(getComputedStyle(n).backgroundColor); if (c && c.a > 0) { stack.push(c); if (c.a === 1) break; } } let base = { r: 14, g: 14, b: 16, a: 1 }; for (let i = stack.length - 1; i >= 0; i--) base = over(stack[i], base); return base; };
    const seen = new Set();
    document.querySelectorAll('body *').forEach(e => {
      if (!vis(e)) return; const own = [...e.childNodes].filter(n => n.nodeType === 3 && n.textContent.trim()).map(n => n.textContent.trim()).join(' '); if (!own) return;
      if (e.closest('[disabled],[aria-disabled=true]')) return;
      const s = getComputedStyle(e); const fg0 = parse(s.color); if (!fg0) return; const bg = bgOf(e); const fg = over({ ...fg0, a: fg0.a * (parseFloat(s.opacity) || 1) }, bg);
      const L1 = lum(fg), L2 = lum(bg), ratio = (Math.max(L1, L2) + .05) / (Math.min(L1, L2) + .05);
      const px = parseFloat(s.fontSize), large = px >= 24 || (px >= 18.66 && parseInt(s.fontWeight) >= 700); const need = large ? 3 : 4.5;
      if (ratio < need) { const k = e.tagName + '.' + e.className + ':' + own.slice(0, 24); if (!seen.has(k)) { seen.add(k); out.push(['contrast', `${ratio.toFixed(2)}:1 < ${need} "${own.slice(0, 40)}" <${e.tagName.toLowerCase()} class="${e.className}">`]); } }
    });
    // target size
    document.querySelectorAll('button,a[href],select,input[type=checkbox]').forEach(e => { if (!vis(e) || e.closest('p,li') && e.tagName === 'A') return; const lab = e.tagName === 'INPUT' && e.closest('label'); const b = (lab || e).getBoundingClientRect(); if (b.width < 24 || b.height < 24) out.push(['target-size', `${Math.round(b.width)}x${Math.round(b.height)} ${(e.getAttribute('aria-label') || e.textContent || '').trim().slice(0, 30)}`]); });
    if (document.documentElement.scrollWidth > window.innerWidth + 1) out.push(['reflow', `horizontal scroll: ${document.documentElement.scrollWidth} > ${window.innerWidth}`]);
    return out;
  });
  r.forEach(([k, m]) => note(name, k, m));
  // keyboard: every focusable shows an indicator when focused via keyboard
  await page.evaluate(() => { const s = document.createElement('span'); s.tabIndex = -1; document.body.prepend(s); s.focus(); s.remove(); window.scrollTo(0, 0); }); await page.keyboard.press('Tab'); let guard = 0; const seen = new Set();
  while (guard++ < 40) {
    const f = await page.evaluate(() => { const e = document.activeElement; if (!e || e === document.body) return null; const s = getComputedStyle(e); const b = e.getBoundingClientRect(); return { id: (e.id || e.getAttribute('aria-label') || e.textContent || e.tagName).toString().trim().slice(0, 30), ring: (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0) || s.boxShadow !== 'none' || !!e.closest('.box:focus-within'),  // composer: the surrounding .box border highlights on focus-within
       vis: b.width > 0 && b.height > 0 }; });
    if (!f || seen.has(f.id)) break; seen.add(f.id); if (f.vis && !f.ring) note(name, 'focus-visible', `no focus indicator on "${f.id}"`);
    await page.keyboard.press('Tab');
  }
  if (seen.size === 0 && !name.includes('privacy') && !name.includes('terms')) note(name, 'keyboard', 'nothing focusable by Tab');
}

(async () => {
  const browser = await chromium.launch();
  for (const [vn, vp] of [['desktop', { width: 1280, height: 800 }], ['mobile', { width: 390, height: 780 }]]) {
    const ctx = await browser.newContext({ viewport: vp }); const page = await ctx.newPage();
    for (const p of ['/', '/login', '/signup', '/forgot', '/privacy', '/terms']) { await page.goto(B + p); await page.waitForTimeout(150); await audit(page, `${vn} ${p}`); }
    // live regions on auth form
    await page.goto(B + '/login'); const live = await page.evaluate(() => ({ err: document.getElementById('err').getAttribute('role'), ok: document.getElementById('ok').getAttribute('role') }));
    if (live.err !== 'alert') note(`${vn} /login`, 'live-region', 'error not role=alert'); if (live.ok !== 'status') note(`${vn} /login`, 'live-region', 'success not role=status');
    const email = `a11y-${vn}@example.com`; await page.goto(B + '/signup'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app');
    execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');c.execute("update users set plan='pro',credits=200,role='admin' where email='${email}'");c.commit()`]);
    await page.reload(); await page.waitForSelector('#send');
    for (const h of ['#/', '#/usage', '#/docs', '#/settings', '#/admin']) { await page.goto(B + '/app' + h); await page.waitForTimeout(400); await audit(page, `${vn} app${h}`); }
    await page.goto(B + '/app'); await page.waitForSelector('#send'); await page.click('.seg button:nth-child(2)'); await page.waitForSelector('.chip'); await audit(page, `${vn} app compare`);
    await page.goto(B + '/app'); await page.fill('textarea', 'hello'); await page.click('#send'); await page.waitForSelector('.md'); await audit(page, `${vn} app after reply`);
    const st = await page.evaluate(() => ({ toast: (document.querySelector('.toast,#toast') || {}).getAttribute && (document.querySelector('.toast,#toast').getAttribute('role') || document.querySelector('.toast,#toast').getAttribute('aria-live')) }));
    await ctx.close();
  }
  await browser.close();
  const uniq = [...new Set(problems)];
  if (uniq.length) { console.log(`A11Y FINDINGS (${uniq.length}):`); uniq.forEach(p => console.log(' - ' + p)); process.exit(1); }
  console.log('PASS accessibility audit: no findings on', 'landing, auth, legal, chat, compare, usage, docs, settings, admin; desktop + mobile');
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
