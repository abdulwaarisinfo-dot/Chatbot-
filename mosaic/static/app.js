'use strict';
const $ = (s, r = document) => r.querySelector(s);
const state = { user: null, csrf: '', models: [], synthCost: 3, convId: null, mode: 'chat', model: null, picks: [], files: [], attach: [], projectId: null, busy: false, ctrl: null, search: '' };

function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') e.className = v; else if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else if (v !== false && v != null) e.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids.flat()) if (k != null && k !== false) e.append(k.nodeType ? k : document.createTextNode(k));
  return e;
}
const ico = n => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); s.setAttribute('class', 'ic'); s.setAttribute('aria-hidden', 'true'); const u = document.createElementNS('http://www.w3.org/2000/svg', 'use'); u.setAttribute('href', '/static/icons.svg#' + n); s.append(u); return s; };
const ibtn = (n, label, fn, cls = '') => h('button', { class: 'btn sm icon ' + cls, title: label, 'aria-label': label, onclick: fn }, ico(n));
function toast(msg) { const t = h('div', { class: 'toast', role: 'status' }, msg); document.body.append(t); setTimeout(() => t.remove(), 3500); }

async function api(path, opts = {}) {
  const o = { method: opts.method || 'GET', headers: {}, credentials: 'same-origin' };
  if (o.method !== 'GET') o.headers['X-CSRF-Token'] = state.csrf;
  if (opts.json !== undefined) { o.headers['Content-Type'] = 'application/json'; o.body = JSON.stringify(opts.json); }
  if (opts.form) o.body = opts.form;
  if (opts.signal) o.signal = opts.signal;
  let r;
  try { r = await fetch(path, o); } catch (e) { if (e.name === 'AbortError') throw e; throw { code: 'network', message: 'Network error. Check your connection and retry.' }; }
  if (r.status === 401 && !path.includes('/auth/')) { location.href = '/login'; throw { code: 'auth', message: 'Signed out' }; }
  if (opts.raw) return r;
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw d.error || { code: 'error', message: 'Something went wrong.' };
  return d;
}

// SSE over fetch (EventSource cannot POST)
async function sse(path, json, onEvent, signal) {
  const r = await api(path, { method: 'POST', json, signal, raw: true });
  if (!r.ok) { const d = await r.json().catch(() => ({})); throw d.error || { code: 'error', message: 'Request failed.' }; }
  const rd = r.body.getReader(), dec = new TextDecoder(); let buf = '';
  for (;;) {
    const { value, done } = await rd.read(); if (done) break;
    buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n');
    let i; while ((i = buf.indexOf('\n\n')) >= 0) {
      const raw = buf.slice(0, i); buf = buf.slice(i + 2);
      let ev = 'message', data = ''; for (const l of raw.split('\n')) { if (l.startsWith('event:')) ev = l.slice(6).trim(); else if (l.startsWith('data:')) data += l.slice(5).trim(); }
      if (data) { try { onEvent(ev, JSON.parse(data)); } catch {} }
    }
  }
}

const planName = p => (p || '').charAt(0).toUpperCase() + (p || '').slice(1);
const modelLabel = id => (state.models.find(m => m.id === id) || {}).label || id;
const canCompare = () => state.user.entitlements.compare;
const cost = () => {
  const c = id => { const m = state.models.find(x => x.id === id) || {}; return m.min_credits != null ? m.min_credits : (m.credits || 0); };
  const extra = state.attach.length ? (state.docExtra || 0) : 0;
  return state.mode === 'chat' ? c(state.model) + extra : state.picks.reduce((a, id) => a + c(id) + extra, 0);
};

async function boot() {
  try {
    const me = await api('/api/me'); state.user = me.user; state.csrf = me.csrf;
    const m = await api('/api/models'); state.models = m.models; state.synthCost = m.synthesis_typical_credits; state.docExtra = m.document_extra_credits || 0; state.notice = m.pricing_notice || [];
  } catch { return; }
  const usable = state.models.filter(x => x.available !== false); state.model = (usable[0] || state.models[0] || {}).id; state.picks = usable.slice(0, 2).map(x => x.id);
  if (state.user.role === 'admin') $('#adminLink').classList.remove('hide');
  $('#newChat').onclick = () => { newConv(); if (location.hash !== '#/chat') location.hash = '#/chat'; else route(); };
  $('#scrim').onclick = () => $('#app').classList.remove('open');
  { const kb = document.querySelector('.searchbox kbd'); if (kb && !/Mac|iPhone|iPad/.test(navigator.platform)) kb.textContent = 'Ctrl K'; }
  document.addEventListener('keydown', e => { if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); $('#app').classList.add('open'); $('#search').focus(); } });
  let t; $('#search').oninput = e => { clearTimeout(t); t = setTimeout(() => { state.search = e.target.value.trim(); loadConvs(true); }, 250); };
  $('#archToggle').onclick = e => { state.showArchived = !state.showArchived; e.target.textContent = state.showArchived ? 'Back to conversations' : 'Archived'; loadConvs(true); };
  window.addEventListener('hashchange', route); updateCredits(state.user.credits); await loadConvs(true); route();
}
function updateCredits(n) { state.user.credits = n; $('#credits').textContent = n + ' credits left'; }

async function loadConvs(reset, before) {
  const box = $('#convs'); if (reset) box.replaceChildren();
  let d; try { d = await api('/api/conversations?' + new URLSearchParams({ ...(state.search ? { q: state.search } : {}), ...(state.projectId ? { project_id: state.projectId } : {}), ...(state.showArchived ? { archived: '1' } : {}), ...(before ? { before } : {}) })); } catch (e) { return; }
  if (reset && !d.items.length) box.append(h('p', { class: 'small muted', style: null }, state.search ? 'No matches.' : 'No conversations yet.'));
  d.items.forEach(c => box.append(convRow(c)));
  const old = $('#more'); if (old) old.remove();
  if (d.next_before) box.append(h('button', { class: 'btn sm', id: 'more', onclick: () => loadConvs(false, d.next_before) }, 'Load more'));
}
function convRow(c) {
  const row = h('div', { class: 'conv' + (c.id === state.convId ? ' active' : ''), role: 'listitem', 'data-id': c.id });
  const t = h('a', { class: 't', href: '#/chat/' + c.id, title: c.title, dir: 'auto' }, c.title);
  t.style.color = 'inherit'; t.style.textDecoration = 'none';
  row.append(t, h('div', { class: 'acts' },
    ibtn('star', c.starred ? 'Unsave' : 'Save conversation', async e => { e.stopPropagation(); await api('/api/conversations/' + c.id, { method: 'PATCH', json: { starred: !c.starred } }); loadConvs(true); }, c.starred ? 'on' : ''),
    ibtn('edit', 'Rename', async e => { e.stopPropagation(); const n = prompt('Rename conversation', c.title); if (n && n.trim()) { await api('/api/conversations/' + c.id, { method: 'PATCH', json: { title: n.trim() } }); loadConvs(true); } }),
    ibtn('folder', c.archived ? 'Unarchive' : 'Archive', async e => { e.stopPropagation(); await api('/api/conversations/' + c.id, { method: 'PATCH', json: { archived: !c.archived } }); if (state.convId === c.id && !c.archived) { newConv(); location.hash = '#/chat'; } loadConvs(true); }),
    ibtn('trash', 'Delete', async e => { e.stopPropagation(); if (!confirm('Delete this conversation? This cannot be undone.')) return; await api('/api/conversations/' + c.id, { method: 'DELETE' }); if (state.convId === c.id) { newConv(); if (location.hash !== '#/chat') location.hash = '#/chat'; else route(); } loadConvs(true); })));
  return row;
}
function newConv() { state.convId = null; state.attach = []; if (state.ctrl) state.ctrl.abort(); }

function route() {
  $('#app').classList.remove('open');
  const ret = new URLSearchParams(location.search).get('billing');  // the payment page sends people back to /app?billing=success|cancel
  if (ret === 'success' || ret === 'cancel') { state.billingReturn = ret; history.replaceState(null, '', location.pathname + '#/usage'); }
  const [, v = 'chat', arg] = location.hash.split('/');
  document.querySelectorAll('.navbtn').forEach(a => a.classList.toggle('active', a.dataset.v === v));
  $('#pageh').textContent = ({ chat: 'Chat', docs: 'Documents', projects: 'Projects', usage: 'Usage and plans', settings: 'Settings', admin: 'Admin' }[v] || 'Chat') + ' - Mosaic';
  const main = $('#main'); main.replaceChildren();
  const bar = h('div', { class: 'topbar' }, h('button', { class: 'btn icon only-m', 'aria-label': 'Open menu', onclick: () => $('#app').classList.add('open') }, ico('menu')));
  main.append(bar);
  ({ chat: viewChat, docs: viewDocs, projects: viewProjects, usage: viewUsage, settings: viewSettings, admin: viewAdmin }[v] || viewChat)(main, bar, arg);
}

/* ---------------- chat + compare ---------------- */
async function viewChat(main, bar, arg) {
  if (arg && arg !== state.convId) { state.convId = arg; }
  const scroll = h('div', { class: 'scroll', id: 'scroll' }); const thread = h('div', { class: 'col1', id: 'thread' }); scroll.append(thread);
  const modeSeg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Mode' },
    h('button', { class: state.mode === 'chat' ? 'on' : '', onclick: () => { state.mode = 'chat'; route(); } }, 'Chat'),
    h('button', { class: state.mode === 'compare' ? 'on' : '', title: canCompare() ? '' : 'Available on paid plans', onclick: () => { if (!canCompare()) return toast('Model comparison is available on Pro and Ultimate.'); state.mode = 'compare'; route(); } }, 'Compare'));
  const sel = h('div', { class: 'row' });
  const costEl = h('span');
  const refreshCost = () => { costEl.textContent = state.models.length ? 'Minimum cost: ' + cost() + ' credit' + (cost() === 1 ? '' : 's') + ', final charge depends on actual usage' + (state.mode === 'compare' ? ' (' + state.picks.length + ' models)' : '') : ''; };
  if (!state.models.length) sel.append(h('span', { class: 'small muted' }, 'No models are available right now.'));
  else if (state.mode === 'chat') {
    const s = h('select', { 'aria-label': 'Model', onchange: e => { state.model = e.target.value; refreshCost(); } }, state.models.map(m => h('option', { value: m.id, selected: m.id === state.model, disabled: m.available === false }, `${m.label} (from ${m.min_credits != null ? m.min_credits : m.credits} cr)` + (m.available === false ? ' · ' + planName(m.min_plan) + ' plan' : ''))));
    sel.append(s);
  } else {
    const chips = h('div', { class: 'chips' });
    state.models.forEach(m => chips.append(h('button', { class: 'chip' + (state.picks.includes(m.id) ? ' on' : ''), 'aria-pressed': state.picks.includes(m.id), disabled: m.available === false, title: m.available === false ? 'Requires the ' + planName(m.min_plan) + ' plan' : '', onclick: e => {
      const max = state.user.entitlements.max_compare_models, on = state.picks.includes(m.id);
      if (on) state.picks = state.picks.filter(x => x !== m.id); else if (state.picks.length < max) state.picks.push(m.id); else return toast('You can compare up to ' + max + ' models.');
      e.currentTarget.classList.toggle('on', !on); e.currentTarget.setAttribute('aria-pressed', String(!on)); refreshCost();
    } }, m.label + ' · from ' + (m.min_credits != null ? m.min_credits : m.credits) + (m.available === false ? ' · ' + planName(m.min_plan) : ''))));
    sel.append(chips);
  }
  if (state.notice && state.notice.length) sel.append(h('details', { class: 'small muted pricing-note' }, h('summary', {}, 'How credits are charged'), h('ul', {}, state.notice.map(t => h('li', {}, t)))));
  bar.append(modeSeg, sel);

  const ta = h('textarea', { rows: 1, placeholder: state.mode === 'compare' ? 'Ask one question, see several answers...' : 'Message...', 'aria-label': 'Message', maxlength: 8000, dir: 'auto' });
  const sendBtn = h('button', { class: 'btn primary icon', 'aria-label': 'Send', id: 'send' }, ico('send'));
  const attachEl = h('div', { class: 'row small' });
  const fileSel = h('button', { class: 'btn sm icon', 'aria-label': 'Attach document', title: 'Attach document', onclick: pickDocs }, ico('paperclip'));
  const box = h('div', { class: 'box' }, fileSel, ta, sendBtn);
  const comp = h('div', { class: 'composer' }, h('div', { class: 'in' }, attachEl, box, h('div', { class: 'cost' }, costEl, h('span', { class: 'muted' }, 'AI can make mistakes. Check important information.'))));
  main.append(scroll, comp);
  const drawAttach = () => { attachEl.replaceChildren(...state.attach.map(f => h('span', { class: 'chip on' }, f.name, ' ', h('button', { class: 'btn sm icon', 'aria-label': 'Remove', onclick: () => { state.attach = state.attach.filter(x => x.id !== f.id); drawAttach(); refreshCost(); } }, ico('x'))))); };
  async function pickDocs() {
    if (!state.user.entitlements.documents) return toast('Document chat is available on paid plans.');
    const d = await api('/api/files'); if (!d.items.length) return toast('Upload a document first in the Documents section.');
    const names = d.items.map((f, i) => (i + 1) + '. ' + f.name).join('\n'); const n = prompt('Attach which document? Enter its number:\n' + names);
    const f = d.items[(parseInt(n, 10) || 0) - 1]; if (f && !state.attach.find(x => x.id === f.id)) { state.attach.push({ id: f.id, name: f.name }); drawAttach(); refreshCost(); }
  }
  ta.addEventListener('input', () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 200) + 'px'; });
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
  sendBtn.onclick = () => state.busy ? stop() : submit();
  function setBusy(b) { state.busy = b; sendBtn.replaceChildren(ico(b ? 'stop' : 'send')); sendBtn.setAttribute('aria-label', b ? 'Stop generating' : 'Send'); }
  function stop() { if (state.ctrl) state.ctrl.abort(); }
  refreshCost(); drawAttach();

  if (state.convId) await loadThread(thread); else thread.append(emptyState());
  scroll.scrollTop = scroll.scrollHeight;

  async function loadThread(thread) {
    thread.replaceChildren(h('p', { class: 'muted' }, h('span', { class: 'spin' }), ' Loading...'));
    try {
      const d = await api('/api/conversations/' + state.convId + '/messages'); thread.replaceChildren(); renderMessages(thread, d.messages);
      if (d.messages.some(m => m.group_id) && canCompare()) { /* keep mode */ }
    } catch (e) { thread.replaceChildren(h('p', { class: 'err' }, e.message || 'Could not load this conversation.')); state.convId = null; }
  }
  function renderMessages(thread, msgs) {
    const groups = new Map(); const order = [];
    for (const m of msgs) {
      if (m.group_id) { if (!groups.has(m.group_id)) { groups.set(m.group_id, { user: null, ans: [], synth: [] }); order.push(['g', m.group_id]); } const g = groups.get(m.group_id); if (m.role === 'user') g.user = m; else if (m.role === 'synthesis') g.synth.push(m); else g.ans.push(m); }
      else order.push(['m', m]);
    }
    order.forEach(([k, v], i) => { if (k === 'm') thread.append(msgEl(v, i === order.length - 1 && v.role === 'assistant')); else renderGroup(thread, v, groups.get(v)); });
  }
  function msgEl(m, last) {
    if (m.role === 'user') return h('div', { class: 'msg user' }, h('div', { class: 'who' }, 'You'), h('div', { class: 'body', dir: 'auto' }, m.content));
    const body = h('div', { class: 'body md' }); body.innerHTML = renderMd(m.content);
    const el = h('div', { class: 'msg' }, h('div', { class: 'who' }, modelLabel(m.model), m.status !== 'complete' ? h('span', { class: 'badge' }, m.status === 'stopped' ? 'Stopped' : 'Incomplete') : null), body,
      h('div', { class: 'acts' }, ibtn('copy', 'Copy response', () => copy(m.content)), last ? ibtn('refresh', 'Regenerate response', () => regenerate()) : null));
    return el;
  }
  function renderGroup(thread, gid, g) {
    if (g.user) thread.append(msgEl(g.user));
    const cmp = h('div', { class: 'cmp', 'data-group': gid, style: null }); cmp.style.setProperty('--n', String(Math.max(g.ans.length, 1)));
    g.ans.forEach(a => cmp.append(pane(gid, a.model, a)));
    thread.append(cmp);
    if (g.ans.filter(a => a.status === 'complete' || a.status === 'stopped').length >= 2) thread.append(synthBar(gid));
    g.synth.forEach(s => thread.append(synthEl(s.content)));
  }
  function pane(gid, model, a) {
    const body = h('div', { class: 'md' }); const st = h('div', { class: 'st' });
    const p = h('div', { class: 'pane' + (a && a.selected ? ' sel' : ''), 'data-model': model }, h('div', { class: 'h' }, h('span', {}, modelLabel(model)), h('span', { class: 'acts' })), body, st);
    const acts = $('.acts', p);
    if (a) { body.innerHTML = renderMd(a.content); setActions(p, gid, model, a.id, a.content); if (a.status !== 'complete') st.textContent = a.status === 'stopped' ? 'Stopped' : 'Incomplete'; }
    else { st.append(h('span', { class: 'spin' }), ' Waiting...'); }
    return p;
  }
  function setActions(p, gid, model, id, text) {
    const acts = $('.acts', p); acts.replaceChildren(
      ibtn('copy', 'Copy response', () => copy(text)),
      ibtn('refresh', 'Regenerate this response', () => compareRun([model], gid)),
      ibtn('check', 'Select as best response', async () => { try { await api('/api/compare/select', { method: 'POST', json: { message_id: id } }); p.parentNode.querySelectorAll('.pane').forEach(x => x.classList.remove('sel')); p.classList.add('sel'); } catch (e) { toast(e.message); } }));
  }
  function synthBar(gid) { return h('div', { class: 'row', 'data-synth': gid }, h('button', { class: 'btn', onclick: () => synthesize(gid) }, ico('merge'), 'Synthesize answers (about ' + state.synthCost + (state.synthCost === 1 ? ' credit' : ' credits') + ', based on length)')); }
  function synthEl(text) { const b = h('div', { class: 'body md' }); b.innerHTML = renderMd(text); return h('div', { class: 'msg' }, h('div', { class: 'who' }, 'Synthesis', h('span', { class: 'badge' }, 'AI-generated, not independently verified')), b, h('div', { class: 'acts' }, ibtn('copy', 'Copy', () => copy(text)))); }
  function copy(t) { navigator.clipboard.writeText(t).then(() => toast('Copied'), () => toast('Copy failed')); }
  function errMsg(e) { return e && e.message ? e.message : 'Something went wrong. Please try again.'; }
  function onMeta(d) { if (d.conversation_id && !state.convId) { state.convId = d.conversation_id; history.replaceState(null, '', '#/chat/' + d.conversation_id); loadConvs(true); } }

  async function submit() {
    const text = ta.value.trim(); if (!text || state.busy) return;
    if (!state.models.length) return toast('No models are available right now.');
    if (state.mode === 'compare' && state.picks.length < 2) return toast('Select at least two models to compare.');
    if (cost() > state.user.credits) { return toast('This needs at least ' + cost() + (cost() === 1 ? ' credit' : ' credits') + ' and you have ' + state.user.credits + '.'); }
    if ($('.empty', thread)) thread.replaceChildren();
    ta.value = ''; ta.style.height = 'auto';
    thread.append(msgEl({ role: 'user', content: text }));
    if (state.mode === 'chat') await chatRun({ content: text }); else await compareRun(state.picks, null, text);
  }
  async function chatRun(extra) {
    const body = h('div', { class: 'body md' }); const who = h('div', { class: 'who' }, modelLabel(state.model));
    const el = h('div', { class: 'msg' }, who, body, h('div', { class: 'acts' })); const status = h('div', { class: 'small muted', role: 'status' }, h('span', { class: 'spin' }), ' Thinking...'); el.append(status); thread.append(el);
    let text = ''; state.ctrl = new AbortController(); setBusy(true);
    const payload = { model: state.model, conversation_id: state.convId, file_ids: state.attach.map(f => f.id), ...extra };
    try {
      await sse('/api/chat', payload, (ev, d) => {
        if (ev === 'meta') onMeta(d);
        else if (ev === 'delta') { text += d.text; status.remove(); body.innerHTML = renderMd(text); scroll.scrollTop = scroll.scrollHeight; }
        else if (ev === 'done') { updateCredits(d.credits); status.remove(); $('.acts', el).append(ibtn('copy', 'Copy response', () => copy(text)), ibtn('refresh', 'Regenerate response', () => regenerate())); }
        else if (ev === 'error') { status.replaceChildren(h('span', { class: 'err' }, d.message), ' ', h('button', { class: 'btn sm', onclick: () => { el.remove(); regenerate(); } }, 'Retry')); }
      }, state.ctrl.signal);
    } catch (e) {
      if (e.name === 'AbortError') { status.remove(); el.append(h('span', { class: 'badge' }, 'Stopped')); }
      else { status.replaceChildren(h('span', { class: 'err' }, errMsg(e)), ' ', e.code === 'insufficient_credits' || e.code === 'upgrade_required' ? h('a', { href: '#/usage' }, 'View plans') : h('button', { class: 'btn sm', onclick: () => { el.remove(); regenerate(); } }, 'Retry')); }
    }
    setBusy(false); state.ctrl = null; refreshBalance();
  }
  async function regenerate() { if (state.busy || !state.convId) return; const last = [...thread.querySelectorAll('.msg:not(.user)')].pop(); if (last) last.remove(); await chatRun({ regenerate: true }); }
  async function refreshBalance() { try { const m = await api('/api/models'); updateCredits(m.credits); } catch {} }

  async function compareRun(models, gid, text) {
    let cmp;
    if (gid) { cmp = thread.querySelector(`.cmp[data-group="${gid}"]`); models.forEach(mid => { const old = cmp.querySelector(`.pane[data-model="${mid}"]`); const np = pane(gid, mid, null); old ? old.replaceWith(np) : cmp.append(np); }); }
    else { cmp = h('div', { class: 'cmp', 'data-group': 'new' }); cmp.style.setProperty('--n', String(models.length)); models.forEach(mid => cmp.append(pane(null, mid, null))); thread.append(cmp); }
    state.ctrl = new AbortController(); setBusy(true); let g = gid; const texts = {}, errors = {};
    const payload = gid ? { models, group_id: gid } : { models, content: text, conversation_id: state.convId, file_ids: state.attach.map(f => f.id) };
    try {
      await sse('/api/compare', payload, (ev, d) => {
        if (ev === 'meta') { onMeta(d); g = d.group_id; cmp.dataset.group = g; return; }
        if (ev === 'complete') return;
        const p = cmp.querySelector(`.pane[data-model="${d.model}"]`); if (!p) return; const body = $('.md', p), st = $('.st', p);
        if (ev === 'delta') { texts[d.model] = (texts[d.model] || '') + d.text; st.replaceChildren(); body.innerHTML = renderMd(texts[d.model]); }
        else if (ev === 'done') { st.replaceChildren(); updateCredits(d.credits); }
        else if (ev === 'error') { errors[d.model] = d.message; st.replaceChildren(h('span', { class: 'err' }, d.message), ' ', h('button', { class: 'btn sm', onclick: () => compareRun([d.model], g) }, 'Retry')); }
      }, state.ctrl.signal);
    } catch (e) { if (e.name !== 'AbortError') { cmp.append(h('p', { class: 'err' }, errMsg(e))); } }
    setBusy(false); state.ctrl = null;
    if (g && state.convId) { const d = await api('/api/conversations/' + state.convId + '/messages').catch(() => null); if (d) { thread.replaceChildren(); renderMessages(thread, d.messages);
      const cm = thread.querySelector(`.cmp[data-group="${g}"]`);  // a failed model has no stored answer: keep its pane, with the reason and Retry, instead of letting it silently vanish
      if (cm) for (const [mid, msg] of Object.entries(errors)) { let np = cm.querySelector(`.pane[data-model="${mid}"]`); if (!np) { np = pane(g, mid, null); cm.append(np); } $('.st', np).replaceChildren(h('span', { class: 'err' }, msg), ' ', h('button', { class: 'btn sm', onclick: () => compareRun([mid], g) }, 'Retry')); }
      if (cm) cm.style.setProperty('--n', String(Math.max(cm.querySelectorAll('.pane').length, 1))); } }
    refreshBalance();
  }
  async function synthesize(gid) {
    if (state.busy) return; const bar = thread.querySelector(`[data-synth="${gid}"]`); if (bar) bar.remove();
    const body = h('div', { class: 'body md' }); const st = h('div', { class: 'small muted' }, h('span', { class: 'spin' }), ' Synthesizing...');
    const el = h('div', { class: 'msg' }, h('div', { class: 'who' }, 'Synthesis', h('span', { class: 'badge' }, 'AI-generated, not independently verified')), body, st); thread.append(el);
    state.ctrl = new AbortController(); setBusy(true); let t = '';
    try { await sse('/api/synthesize', { group_id: gid }, (ev, d) => { if (ev === 'delta') { t += d.text; st.remove(); body.innerHTML = renderMd(t); } else if (ev === 'done') updateCredits(d.credits); else if (ev === 'error') st.replaceChildren(h('span', { class: 'err' }, d.message)); }, state.ctrl.signal); }
    catch (e) { if (e.name !== 'AbortError') st.replaceChildren(h('span', { class: 'err' }, errMsg(e))); }
    setBusy(false); state.ctrl = null; refreshBalance();
  }
}
function emptyState() {
  return h('div', { class: 'empty' }, h('h2', {}, state.models.length ? 'What would you like to work on?' : 'No models connected yet'),
    h('p', {}, state.models.length ? (canCompare() ? 'Ask a question, or switch to Compare to see several models answer at once.' : 'Ask a question. Upgrade to compare models side by side.') : 'An administrator needs to configure at least one model provider.'));
}

/* ---------------- documents ---------------- */
async function viewDocs(main) {
  const p = h('div', { class: 'panel' }, h('h2', {}, 'Documents'), h('p', { class: 'muted' }, 'Upload PDF, TXT or DOCX files, then attach them to a message with the paperclip. Only relevant passages are sent to the model.')); main.append(h('div', { class: 'scroll' }, p));
  if (!state.user.entitlements.documents) { p.append(h('p', {}, 'Document chat is available on paid plans. ', h('a', { href: '#/usage' }, 'See plans'))); return; }
  const err = h('p', { class: 'err', role: 'alert' }); const prog = h('p', { class: 'small muted' });
  const input = h('input', { type: 'file', accept: '.pdf,.txt,.docx', class: 'hide' });
  input.onchange = () => { const f = input.files[0]; if (!f) return; err.textContent = ''; const fd = new FormData(); fd.append('file', f);
    const x = new XMLHttpRequest(); x.open('POST', '/api/files'); x.setRequestHeader('X-CSRF-Token', state.csrf);
    x.upload.onprogress = e => { if (e.lengthComputable) prog.textContent = 'Uploading ' + Math.round(e.loaded / e.total * 100) + '%'; };
    x.onload = () => { prog.textContent = ''; let d = {}; try { d = JSON.parse(x.responseText); } catch {} if (x.status >= 200 && x.status < 300) { toast('Uploaded'); list(); } else err.textContent = (d.error && d.error.message) || 'Upload failed.'; input.value = ''; };
    x.onerror = () => { prog.textContent = ''; err.textContent = 'Upload failed. Check your connection.'; }; prog.textContent = 'Uploading...'; x.send(fd); };
  p.append(h('button', { class: 'btn primary', onclick: () => input.click() }, ico('plus'), 'Upload document'), input, prog, err);
  const wrap = h('div', { class: 'tbl-wrap' }); p.append(wrap);
  async function list() {
    const d = await api('/api/files'); wrap.replaceChildren(d.items.length ? h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, h('th', {}, 'Name'), h('th', {}, 'Type'), h('th', {}, 'Size'), h('th', {}))),
      h('tbody', {}, d.items.map(f => h('tr', {}, h('td', {}, f.name), h('td', {}, f.kind.toUpperCase()), h('td', {}, (f.size / 1024).toFixed(0) + ' KB'),
        h('td', {}, h('a', { class: 'btn sm', href: '/api/files/' + f.id + '/download' }, 'Download'), ' ', h('button', { class: 'btn sm danger', onclick: async () => { if (confirm('Delete this document?')) { await api('/api/files/' + f.id, { method: 'DELETE' }); list(); } } }, 'Delete')))))) : h('p', { class: 'muted' }, 'No documents yet.'));
  }
  list();
}

/* ---------------- projects ---------------- */
async function viewProjects(main) {
  const p = h('div', { class: 'panel' }, h('h2', {}, 'Projects'), h('p', { class: 'muted' }, 'Group related conversations. Open a project to filter the sidebar to it.')); main.append(h('div', { class: 'scroll' }, p));
  if (!state.user.entitlements.projects) { p.append(h('p', {}, 'Projects are available on paid plans. ', h('a', { href: '#/usage' }, 'See plans'))); return; }
  const name = h('input', { type: 'text', placeholder: 'New project name', maxlength: 80, 'aria-label': 'Project name' });
  p.append(h('div', { class: 'row' }, name, h('button', { class: 'btn primary', onclick: async () => { if (!name.value.trim()) return; try { await api('/api/projects', { method: 'POST', json: { name: name.value } }); name.value = ''; list(); } catch (e) { toast(e.message); } } }, 'Create')));
  const wrap = h('div'); p.append(wrap);
  async function list() {
    const d = await api('/api/projects');
    wrap.replaceChildren(h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('tbody', {}, state.projectId ? h('tr', {}, h('td', { colspan: 3 }, h('button', { class: 'btn sm', onclick: () => { state.projectId = null; loadConvs(true); list(); } }, 'Show all conversations'))) : null,
      d.items.length ? d.items.map(x => h('tr', {}, h('td', {}, x.name, state.projectId === x.id ? h('span', { class: 'badge' }, 'Filtering') : null), h('td', { class: 'muted' }, x.conversations + ' conversations'),
        h('td', {}, h('button', { class: 'btn sm', onclick: () => { state.projectId = x.id; loadConvs(true); list(); } }, 'Open'), ' ',
          h('button', { class: 'btn sm', onclick: async () => { const n = prompt('Rename project', x.name); if (n && n.trim()) { await api('/api/projects/' + x.id, { method: 'PATCH', json: { name: n } }); list(); } } }, 'Rename'), ' ',
          h('button', { class: 'btn sm danger', onclick: async () => { if (confirm('Delete this project? Conversations are kept.')) { await api('/api/projects/' + x.id, { method: 'DELETE' }); if (state.projectId === x.id) state.projectId = null; loadConvs(true); list(); } } }, 'Delete')))) : h('tr', {}, h('td', { class: 'muted' }, 'No projects yet.'))))));
  }
  list();
}

/* ---------------- usage + billing ---------------- */
async function viewUsage(main) {
  const p = h('div', { class: 'panel' }, h('h2', {}, 'Usage and billing')); main.append(h('div', { class: 'scroll' }, p));
  let u, b, plans; try { [u, b, plans] = await Promise.all([api('/api/usage'), api('/api/billing'), api('/api/plans')]); } catch (e) { p.append(h('p', { class: 'err' }, e.message)); return; }
  const pct = Math.min(100, Math.round(u.credits / Math.max(u.monthly_credits, 1) * 100));
  p.append(h('div', { class: 'cell' }, h('div', { class: 'row' }, h('strong', {}, u.plan_label + ' plan'), h('span', { class: 'muted' }, u.credits + ' of ' + u.monthly_credits + ' monthly credits remaining')),
    h('div', { class: 'meter' }, (() => { const i = h('i'); i.style.width = pct + '%'; return i; })()),
    h('p', { class: 'small muted' }, u.consumed_this_period + ' credits used this period. Resets ' + new Date(u.period_resets_at * 1000).toLocaleDateString() + '. Unused credits do not roll over.')));
  const msg = h('p', { class: 'err', role: 'alert' }); const canPay = b.payments_enabled && (b.currencies || []).includes('USD');
  const buy = async (plan, btn) => { btn.disabled = true; msg.textContent = ''; try { const r = await api('/api/billing/checkout', { method: 'POST', json: { plan, currency: 'USD' } }); location.href = r.url; } catch (e) { msg.textContent = e.message; btn.disabled = false; } };
  const rank = Object.keys(plans.plans); const cur = rank.indexOf(u.plan);
  if (state.billingReturn === 'success') p.append(h('p', { class: 'cell', role: 'status', id: 'bill-ok' }, 'Thanks. Your plan updates as soon as the payment is confirmed, usually within a minute. If it still shows the old plan after a few minutes, contact support and quote your email address.'));
  if (state.billingReturn === 'cancel') p.append(h('p', { class: 'cell muted', role: 'status', id: 'bill-cancel' }, 'Checkout was cancelled. You have not been charged.'));
  state.billingReturn = null;
  p.append(h('h3', {}, 'Plans'), canPay ? null : h('p', { class: 'small muted', id: 'bill-msg' }, b.message), h('div', { class: 'grid' }, Object.entries(plans.plans).map(([k, pl]) => { const btn = h('button', { class: 'btn primary sm', 'data-plan': k, onclick: ev => buy(k, ev.currentTarget) }, 'Upgrade to ' + pl.label);
    return h('div', { class: 'cell' }, h('strong', {}, pl.label + (u.plan === k ? ' (current)' : '')), h('div', { class: 'small muted' }, (pl.price_usd ? '$' + pl.price_usd + '/month' : 'Free') + ' · ' + pl.monthly_credits + ' credits'), h('div', { class: 'small muted' }, pl.compare ? 'Comparison, documents, projects' : 'Basic chat'), canPay && pl.price_usd && rank.indexOf(k) > cur ? btn : null); })), msg);
  p.append(h('h3', {}, 'Request history'));
  const wrap = h('div', { class: 'tbl-wrap' }); p.append(wrap);
  const tbody = h('tbody'); wrap.append(h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ['When', 'Model', 'Credits', 'Status'].map(t => h('th', {}, t)))), tbody));
  const add = d => { d.items.forEach(r => tbody.append(h('tr', {}, h('td', {}, new Date(r.created_at * 1000).toLocaleString()), h('td', {}, modelLabel(r.model)), h('td', {}, r.status === 'failed' || r.status === 'stopped_empty' ? '0 (refunded)' : String(r.credits)), h('td', {}, r.status.replace('_', ' '))))); if (!d.items.length && !tbody.children.length) tbody.append(h('tr', {}, h('td', { class: 'muted', colspan: 4 }, 'No requests yet.'))); const old = $('#umore'); if (old) old.remove(); if (d.next_before) p.append(h('button', { class: 'btn sm', id: 'umore', onclick: async () => add(await api('/api/usage?before=' + d.next_before)) }, 'Load more')); };
  add(u);
}

/* ---------------- admin two-factor (settings) ---------------- */
function mfaPanel() {
  const box = h('div'); const msg = h('p', { class: 'err', role: 'alert' });
  const field = (id, label, type) => [h('label', { for: id }, label), h('input', { id, type: type || 'text', autocomplete: 'off' })];
  async function render() {
    let s; try { s = await api('/api/admin/mfa'); } catch (e) { box.replaceChildren(h('p', { class: 'err' }, e.message)); return; }
    const kids = [h('h3', {}, 'Two-factor authentication (admin)')];
    if (!s.available) kids.push(h('p', { class: 'muted small' }, 'Not configured on this server (MFA_ENCRYPTION_KEY is not set).'));
    else if (s.enabled) {
      kids.push(h('p', { class: 'small' }, 'On. Recovery codes left: ' + s.recovery_codes_left + '.'), ...field('mfa-pw', 'Password', 'password'), ...field('mfa-off', 'Authentication or recovery code'), msg,
        h('button', { class: 'btn danger', onclick: async () => { try { await api('/api/admin/mfa/disable', { method: 'POST', json: { password: $('#mfa-pw').value, code: $('#mfa-off').value } }); render(); } catch (e) { msg.textContent = e.message; } } }, 'Turn off two-factor'));
    } else if (s.pending) {
      kids.push(h('p', { class: 'small' }, 'Add this key to your authenticator app, then enter a code to confirm:'), h('code', { id: 'mfa-secret' }, state.mfaSecret || ''), ...field('mfa-code', 'Authentication code'), msg,
        h('button', { class: 'btn primary', onclick: async () => { try { const r = await api('/api/admin/mfa/enable', { method: 'POST', json: { code: $('#mfa-code').value } }); box.replaceChildren(h('h3', {}, 'Recovery codes'), h('p', { class: 'small' }, 'Save these now. Each works once and they will not be shown again.'), h('pre', {}, r.recovery_codes.join('\n'))); } catch (e) { msg.textContent = e.message; } } }, 'Confirm and turn on'));
    } else {
      kids.push(h('p', { class: 'muted small' }, s.required ? 'Required by this server for admin tools.' : 'Recommended: protects admin tools with a second step at sign-in.'), msg,
        h('button', { class: 'btn', onclick: async () => { try { const r = await api('/api/admin/mfa/setup', { method: 'POST' }); state.mfaSecret = r.secret; render(); } catch (e) { msg.textContent = e.message; } } }, 'Set up two-factor'));
    }
    box.replaceChildren(...kids);
  }
  render(); return box;
}

/* ---------------- settings ---------------- */
function viewSettings(main) {
  const pcMsg = h('p', { class: 'muted small', role: 'status' });
  const err = h('p', { class: 'err', role: 'alert' }); const pw = h('input', { type: 'password', autocomplete: 'current-password', 'aria-label': 'Password' });
  main.append(h('div', { class: 'scroll' }, h('div', { class: 'panel' }, h('h2', {}, 'Settings'), h('p', {}, h('strong', {}, 'Email: '), state.user.email), h('p', {}, h('strong', {}, 'Plan: '), state.user.plan_label),
    h('div', { class: 'row' }, h('button', { class: 'btn', onclick: async () => { await api('/api/auth/logout', { method: 'POST' }); location.href = '/'; } }, ico('logout'), 'Sign out')),
    h('h3', {}, 'Privacy'), h('label', { class: 'row', for: 'pc' }, h('input', { type: 'checkbox', id: 'pc', checked: state.user.prompt_cache !== false, onchange: async e => { const v = e.target.checked; try { await api('/api/me/preferences', { method: 'PATCH', json: { prompt_cache: v } }); state.user.prompt_cache = v; pcMsg.textContent = 'Saved.'; } catch (x) { e.target.checked = !v; pcMsg.textContent = x.message; } } }), ' Allow Anthropic prompt caching for Claude models'),
    h('p', { class: 'muted small' }, 'When on, long Claude conversations may be held by Anthropic for about 5 minutes to make follow-ups cheaper. Document excerpts are never cached. Turning it off applies to your next message.'), pcMsg,
    ...(state.user.role === 'admin' ? [mfaPanel()] : []),
    h('h3', {}, 'Your data'), h('p', { class: 'muted small' }, 'Download your conversations, projects, file list, usage and credit history as JSON.'), h('a', { class: 'btn', href: '/api/account/export', download: 'mosaic-export.json' }, 'Export my data'),
    h('h3', {}, 'Delete account'), h('p', { class: 'muted small' }, 'Permanently deletes your account, conversations and files. This cannot be undone.'), h('label', {}, 'Confirm with your password'), pw, err,
    h('button', { class: 'btn danger', onclick: async () => { if (!pw.value) { err.textContent = 'Enter your password.'; return; } if (!confirm('Permanently delete your account and all data?')) return; try { await api('/api/account', { method: 'DELETE', json: { password: pw.value } }); location.href = '/'; } catch (e) { err.textContent = e.message; } } }, 'Delete my account'))));
}

/* ---------------- admin ---------------- */
function financePanel(f) {
  const m = f.measured, e = f.estimated, u = f.unavailable, usd = v => v == null ? 'n/a' : '$' + Number(v).toFixed(v < 1 ? 6 : 2);
  const row = (k, v, cls) => h('tr', {}, h('td', {}, k), h('td', { class: cls || '' }, String(v)));
  const tag = (t, c) => h('span', { class: 'badge ' + c }, t);
  const tbl = rows => h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('tbody', {}, rows)));
  return h('div', { id: 'finance' },
    h('h3', {}, 'Finance, last ' + f.window_days + ' days'),
    h('h4', {}, 'Measured ', tag('MEASURED', 'ok'), h('span', { class: 'muted' }, ' counted from our own database')),
    tbl([row('Users (verified)', m.users_total + ' (' + m.users_verified + ')'), row('Daily active users', m.daily_active_users), row('Paying subscribers (verified payment webhook)', m.paying_subscribers),
      row('Complimentary plans (admin-granted)', m.complimentary_plan_holders), row('Requests / failed', m.requests + ' / ' + m.failed_requests), row('Provider API calls (incl. retries, compare, synthesis)', m.provider_api_calls),
      row('Credits charged', m.credits_charged), row('Tokens in / cached / out / reasoning', [m.tokens.input, m.tokens.cached, m.tokens.output, m.tokens.reasoning].join(' / '))]),
    h('h4', {}, 'Estimated ', tag('ESTIMATE', 'warn'), h('span', { class: 'muted' }, ' ' + e.basis)),
    tbl([row('API spend (window)', usd(e.api_spend_usd), 'est'), row('API spend per 30 days', usd(e.api_spend_usd_per_30d), 'est'), row('Part of it from character-count token estimates', usd(e.of_which_token_estimated_usd), 'est'),
      row('Spent on failed requests', usd(e.wasted_on_failed_requests_usd), 'est'), row('API cost per credit charged (assumed value ' + usd(e.assumed_credit_value_usd) + ')', usd(e.api_cost_per_credit_charged_usd), 'est'),
      row('Projected MRR at list price', usd(e.projected_mrr_list_usd), 'est'), row('Projected MRR after assumed fees', usd(e.projected_mrr_after_assumed_fees_usd) + ' (' + e.assumed_payment_fees + ')', 'est'),
      row('Gross margin (estimate)', e.gross_margin_pct == null ? 'n/a: ' + e.gross_margin_note : e.gross_margin_pct + '%. ' + e.gross_margin_note, 'est')]),
    h('h4', {}, 'API spend by model ', tag('ESTIMATE', 'warn')),
    h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ['Model', 'Requests', 'Failed', 'API calls', 'Credits', 'Est. USD'].map(t => h('th', {}, t)))),
      h('tbody', {}, e.api_spend_by_model.length ? e.api_spend_by_model.map(r => h('tr', {}, h('td', {}, r.model), h('td', {}, r.requests), h('td', {}, r.failed), h('td', {}, r.api_calls), h('td', {}, r.credits_charged), h('td', {}, usd(r.usd)))) : h('tr', {}, h('td', { colspan: 6, class: 'muted' }, 'No usage yet.'))))),
    h('h4', {}, 'Not available ', tag('NOT RECORDED', 'bad')),
    tbl([row('Actual revenue', u.actual_revenue_usd == null ? 'Not recorded. ' + u.actual_revenue_reason : usd(u.actual_revenue_usd)), row('Vendor invoices', u.vendor_invoices)]));
}

async function viewAdmin(main) {
  const p = h('div', { class: 'panel' }, h('h2', {}, 'Admin')); main.append(h('div', { class: 'scroll' }, p));
  if (state.user.role !== 'admin') { p.append(h('p', {}, 'Not allowed.')); return; }
  let s, u; try { [s, u] = await Promise.all([api('/api/admin/stats'), api('/api/admin/users')]); } catch (e) { p.append(h('p', { class: 'err' }, e.message)); return; }
  p.append(h('p', { class: 'muted' }, s.users + ' users. ' + Object.entries(s.by_plan).map(([k, v]) => k + ': ' + v).join(', ')));
  try { const f = await api('/api/admin/finance?days=30'); p.append(financePanel(f)); } catch (e) { p.append(h('p', { class: 'err' }, e.message)); }
  p.append(h('h3', {}, 'Models'), h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('tbody', {}, s.models.map(m => h('tr', {}, h('td', {}, m.id), h('td', {}, m.configured ? 'Configured' : 'Missing API key or model id'),
    h('td', {}, h('button', { class: 'btn sm', onclick: async () => { await api('/api/admin/model', { method: 'POST', json: { model_id: m.id, enabled: !m.enabled } }); route(); } }, m.enabled ? 'Disable' : 'Enable'))))))));
  p.append(h('h3', {}, 'Usage, last 30 days'), h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ['Model', 'Requests', 'Failed', 'Credits'].map(t => h('th', {}, t)))), h('tbody', {}, s.per_model_30d.map(r => h('tr', {}, h('td', {}, r.model), h('td', {}, r.requests), h('td', {}, r.failed), h('td', {}, r.credits)))))));
  p.append(h('h3', {}, 'Recent provider errors'), h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('tbody', {}, s.recent_errors.length ? s.recent_errors.map(r => h('tr', {}, h('td', {}, new Date(r.created_at * 1000).toLocaleString()), h('td', {}, r.model), h('td', {}, r.error_code))) : h('tr', {}, h('td', { class: 'muted' }, 'None'))))));
  p.append(h('h3', {}, 'Users'), h('div', { class: 'tbl-wrap' }, h('table', { class: 'tbl' }, h('thead', {}, h('tr', {}, ['Email', 'Plan', 'Credits', 'Status', 'Actions'].map(t => h('th', {}, t)))), h('tbody', {}, u.items.map(x => h('tr', {}, h('td', {}, x.email), h('td', {}, x.plan), h('td', {}, x.credits), h('td', {}, x.disabled ? 'Disabled' : 'Active'),
    h('td', {}, h('button', { class: 'btn sm', onclick: async () => { const a = parseInt(prompt('Credit adjustment (negative to remove)'), 10); if (!a) return; const r = prompt('Reason (audited)'); if (!r) return; try { await api('/api/admin/credits', { method: 'POST', json: { user_id: x.id, amount: a, reason: r } }); route(); } catch (e) { toast(e.message); } } }, 'Credits'), ' ',
      h('button', { class: 'btn sm', onclick: async () => { const pl = prompt('Set plan: free, pro or ultimate (30 days, complimentary)'); if (!['free', 'pro', 'ultimate'].includes(pl)) return; await api('/api/admin/user', { method: 'POST', json: { user_id: x.id, plan: pl } }); route(); } }, 'Plan'), ' ',
      h('button', { class: 'btn sm danger', onclick: async () => { try { await api('/api/admin/user', { method: 'POST', json: { user_id: x.id, disabled: !x.disabled } }); route(); } catch (e) { toast(e.message); } } }, x.disabled ? 'Enable' : 'Disable'))))))));
}
boot();
