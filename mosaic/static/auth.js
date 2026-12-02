const mode = location.pathname.replace('/', '') || 'login';
const $ = id => document.getElementById(id);
const titles = { login: 'Sign in', signup: 'Create your account', forgot: 'Reset your password', reset: 'Choose a new password', verify: 'Confirming your email' };
$('title').textContent = titles[mode] || titles.login; document.title = (titles[mode] || 'Sign in') + ' - Mosaic';
if (mode === 'forgot') $('pwRow').classList.add('hide');
if (mode === 'verify') { $('pwRow').classList.add('hide'); $('emailRow').classList.add('hide'); $('go').textContent = 'Confirm my email'; }
if (mode === 'reset') { $('emailRow').classList.add('hide'); $('password').autocomplete = 'new-password'; $('hint').classList.remove('hide'); }
if (mode === 'signup') { $('password').autocomplete = 'new-password'; $('hint').classList.remove('hide'); }
const gErr = { google_cancelled: 'Google sign-in was cancelled.', google_failed: 'Google sign-in failed. Please try again.', google_unverified: 'Your Google email address is not verified, so we cannot sign you in with it.', disabled: 'This account is disabled.', admin_use_password: 'Admin accounts must sign in with email and password.' };
const gCode = new URLSearchParams(location.search).get('error');
if (gCode && Object.prototype.hasOwnProperty.call(gErr, gCode)) $('err').textContent = gErr[gCode];
if (mode === 'login' || mode === 'signup') fetch('/api/auth/providers').then(r => r.ok ? r.json() : {}).then(d => { if (d && d.google === true) $('gwrap').classList.remove('hide'); }).catch(() => {});
const L = $('links');
const link = (h, t) => { const a = document.createElement('a'); a.href = h; a.textContent = t; return a; };
if (mode === 'login') { L.append(link('/signup', 'Create an account'), ' · ', link('/forgot', 'Forgot password?')); }
else L.append(link('/login', 'Back to sign in'));
if (mode === 'signup') { const p = document.createElement('p'); p.className = 'small muted'; p.append('By continuing you agree to the ', link('/terms', 'Terms'), ' and ', link('/privacy', 'Privacy Policy'), '.'); L.parentNode.append(p); }
$('f').addEventListener('submit', async e => {
  e.preventDefault(); $('err').textContent = ''; $('ok').textContent = '';
  const btn = $('go'); btn.disabled = true;
  const email = $('email').value.trim(), password = $('password').value;
  const url = { login: '/api/auth/login', signup: '/api/auth/signup', forgot: '/api/auth/forgot', reset: '/api/auth/reset', verify: '/api/auth/verify' }[mode];
  const body = mode === 'forgot' ? { email } : (mode === 'reset' || mode === 'verify') ? { token: new URLSearchParams(location.search).get('token') || '', password } : { email, password };
  if (mode === 'login' && !$('mfaRow').classList.contains('hide')) body.mfa_code = $('mfa').value.trim();
  try {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      $('err').textContent = (d.error && d.error.message) || 'Something went wrong. Try again.';
      if (mode === 'login' && d.error && (d.error.code === 'mfa_required' || d.error.code === 'bad_mfa')) { $('mfaRow').classList.remove('hide'); $('mfa').focus(); }
      if (mode === 'login' && d.error && d.error.code === 'email_not_verified') {
        const b = document.createElement('button'); b.type = 'button'; b.className = 'btn'; b.textContent = 'Send a new confirmation link';
        b.onclick = async () => { b.disabled = true; const rr = await fetch('/api/auth/resend', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ email }) }); const dd = await rr.json().catch(() => ({})); $('ok').textContent = dd.message || 'Try again later.'; };
        $('err').append(' ', b);
      }
    }
    else if (mode === 'forgot') $('ok').textContent = d.message;
    else if (mode === 'verify') { $('ok').textContent = 'Email confirmed. Redirecting to sign in...'; setTimeout(() => location.href = '/login', 1200); }
    else if (mode === 'signup' && d.verification_required) { $('ok').textContent = d.message; $('f').querySelectorAll('input').forEach(i => i.disabled = true); }
    else if (mode === 'reset') { $('ok').textContent = 'Password updated. Redirecting to sign in...'; setTimeout(() => location.href = '/login', 1200); }
    else location.href = '/app';
  } catch { $('err').textContent = 'Network error. Check your connection and try again.'; }
  btn.disabled = false;
});
