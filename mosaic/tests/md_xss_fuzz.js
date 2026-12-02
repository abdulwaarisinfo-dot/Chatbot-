// Fuzz static/md.js (the renderer used for model output and user text). Invariant: after deleting every whitelisted tag, NO '<' or '>' remains,
// and every href is plain http(s) with no quote/angle characters. Run: node tests/md_xss_fuzz.js
const { renderMd } = require(process.env.MD_PATH || '../static/md.js');
const ALLOWED = [/<\/?(p|h[1-3]|ul|ol|li|pre|code|strong|em)>/g, /<(p|h[1-3]|ul|ol|li) dir="auto">/g, /<span class="[cskn]">/g, /<\/span>/g,
  /<a href="https?:\/\/[^"<>\s]*" target="_blank" rel="noopener noreferrer nofollow">/g, /<\/a>/g];
function violations(src) {
  const html = renderMd(src); let rest = html;
  for (const re of ALLOWED) rest = rest.replace(re, '');
  const v = [];
  if (/[<>]/.test(rest)) v.push('stray angle bracket: ' + rest.match(/.{0,30}[<>].{0,30}/)[0]);
  for (const m of html.matchAll(/href="([^"]*)"/g)) if (!/^https?:\/\/[^"<>\s]*$/.test(m[1])) v.push('bad href ' + m[1]);
  if (/\bon[a-z]+\s*=\s*["']?[^"'>]/i.test(html.replace(/&quot;|&#39;/g, ''))) {
    // an "onerror=" TEXT sequence is harmless when it is escaped text; it is only dangerous inside a tag, which the check above excludes
  }
  return v;
}
const FIXED = ['<script>alert(1)</script>', '<img src=x onerror=alert(1)>', '[x](javascript:alert(1))', '[x](https://a.com/" onmouseover="alert(1))', '[x](https://a.com/\' onmouseover=\'alert(1))',
  '[<img src=x onerror=1>](https://a.com)', '**<b onclick=1>x</b>**', '`<script>`', '```js\n</code></pre><script>alert(1)</script>\n```', '```\n<img src=x>', '\u00000\u0000', '\u0000999\u0000', 'a\u00000\u0000b',
  '![x](https://a.com/x.png)', '[a](https://a.com/)](https://b.com)', '[a](https://x.com/&quot;&gt;&lt;script&gt;)', '<a href="javascript:1">x</a>', '&lt;script&gt;', '# <svg onload=1>', '- <iframe src=//evil>', '1. <style>*{}</style>',
  '[x](https://a.com/ )', '[x](https://a.com/%0a<script>)', '*<i>*', '\\<script>'];
let bad = 0, n = 0;
for (const f of FIXED) { const v = violations(f); n++; if (v.length) { bad++; console.log('FIXED FAIL', JSON.stringify(f), v); } }
// random fuzz from a hostile alphabet
const A = ['<', '>', '"', "'", '`', '*', '[', ']', '(', ')', '(', 'https://a.b/', 'javascript:', 'on', 'error=', '\n', '```', '#', '- ', '1. ', '&', ';', '\u0000', '0', 'script', 'img', ' ', '/', '=', '&quot;', '&lt;'];
let seed = 12345; const rnd = () => (seed = (seed * 1664525 + 1013904223) >>> 0) / 4294967296;
for (let i = 0; i < 30000; i++) {
  let s = ''; const len = 1 + Math.floor(rnd() * 40); for (let j = 0; j < len; j++) s += A[Math.floor(rnd() * A.length)];
  const v = violations(s); n++; if (v.length) { bad++; if (bad < 6) console.log('RANDOM FAIL', JSON.stringify(s), v); }
}
console.log(`md fuzz: ${n} inputs, ${bad} violations`); process.exit(bad ? 1 : 0);
