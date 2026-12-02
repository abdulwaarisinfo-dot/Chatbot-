// Minimal, XSS-safe markdown: everything is HTML-escaped FIRST, then a small whitelist of constructs is re-added.
const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const KW = /\b(function|const|let|var|return|if|else|for|while|class|import|from|export|def|async|await|try|catch|except|new|true|false|null|None|True|False|in|of|raise|throw|switch|case|break|continue|struct|fn|pub|use|impl|int|void|string)\b/g;
function hl(code) { // code is already escaped; tokenise strings/comments/numbers/keywords with one pass
  return code.replace(/(\/\/[^\n]*|#[^\n]*)|(&quot;(?:[^&\n]|&(?!quot;))*?&quot;|&#39;(?:[^&\n]|&(?!#39;))*?&#39;)|(\b\d+(?:\.\d+)?\b)|(\b[A-Za-z_]+\b)/g,
    (m, c, s, n, w) => c ? `<span class="c">${c}</span>` : s ? `<span class="s">${s}</span>` : n ? `<span class="n">${n}</span>` : (w && w.match(KW) && w.match(KW)[0] === w) ? `<span class="k">${w}</span>` : m);
}
function inline(t) {
  t = t.replace(/`([^`\n]+)`/g, (_, c) => `<code>${c}</code>`);
  t = t.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>').replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, '$1<em>$2</em>');
  t = t.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer nofollow">$1</a>');
  return t;
}
function renderMd(src) {
  const blocks = []; let text = esc(src);
  text = text.replace(/```([\w+-]*)\n([\s\S]*?)(```|$)/g, (_, lang, code) => { blocks.push(`<pre><code>${hl(code.replace(/\n$/, ''))}</code></pre>`); return `\u0000${blocks.length - 1}\u0000`; });
  const out = []; let list = null;
  const close = () => { if (list) { out.push(`</${list}>`); list = null; } };
  for (const line of text.split('\n')) {
    let m;
    if ((m = line.match(/^\u0000(\d+)\u0000$/))) { close(); out.push(blocks[+m[1]]); }
    else if ((m = line.match(/^(#{1,3})\s+(.*)$/))) { close(); out.push(`<h${m[1].length} dir="auto">${inline(m[2])}</h${m[1].length}>`); }
    else if ((m = line.match(/^\s*[-*]\s+(.*)$/))) { if (list !== 'ul') { close(); out.push('<ul dir="auto">'); list = 'ul'; } out.push(`<li dir="auto">${inline(m[1])}</li>`); }
    else if ((m = line.match(/^\s*\d+[.)]\s+(.*)$/))) { if (list !== 'ol') { close(); out.push('<ol dir="auto">'); list = 'ol'; } out.push(`<li dir="auto">${inline(m[1])}</li>`); }
    else if (!line.trim()) close();
    else { close(); out.push(`<p dir="auto">${inline(line)}</p>`); }
  }
  close();
  return out.join('').replace(/\u0000(\d+)\u0000/g, (_, i) => blocks[+i]);
}
if (typeof module !== 'undefined') module.exports = { renderMd };
