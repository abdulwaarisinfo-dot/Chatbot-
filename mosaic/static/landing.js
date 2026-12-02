(async () => {
  const el = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
  try {
    const p = await (await fetch('/api/providers')).json();
    const box = document.getElementById('providers'); box.replaceChildren();
    if (!p.providers.length) box.append(el('span', 'muted', 'Models are being connected. Check back soon.'));
    p.providers.forEach(n => box.append(el('span', 'chip', n)));
  } catch { document.getElementById('providers').textContent = ''; }
  try {
    const d = await (await fetch('/api/plans')).json();
    const box = document.getElementById('plans');
    Object.values(d.plans).forEach(pl => {
      const c = el('div', 'cell plan'); c.append(el('h3', '', pl.label));
      const pr = el('div', 'price', pl.price_usd ? '$' + pl.price_usd : '$0'); pr.append(el('span', 'small muted', pl.price_usd ? ' /month' : ''));
      c.append(pr);
      const ul = el('ul');
      [pl.monthly_credits + ' credits per month', pl.compare ? 'Compare up to ' + pl.max_compare_models + ' models' : 'Basic AI chat', pl.documents ? 'Document chat (up to ' + pl.max_upload_mb + ' MB files)' : null, pl.projects ? 'Saved projects' : null, pl.daily_requests + ' requests per day'].filter(Boolean).forEach(t => ul.append(el('li', '', t)));
      c.append(ul); c.append(el('p')); const a = el('a', 'btn' + (pl.price_usd === 9 ? ' primary' : ''), pl.price_usd ? 'Get ' + pl.label : 'Start for free'); a.href = '/signup'; c.append(a);
      box.append(c);
    });
  } catch {}
})();
