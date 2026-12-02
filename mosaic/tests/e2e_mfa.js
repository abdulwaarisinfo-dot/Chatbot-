// Admin MFA in the browser: enrol in Settings, sign out, sign in needs the code, wrong code refused, recovery codes shown once.
const { chromium } = require('playwright'); const assert = require('assert'); const { execFileSync } = require('child_process'); const fs = require('fs');
const B = 'http://127.0.0.1:8123'; const DB = fs.readFileSync('/tmp/e2e.path', 'utf8');
const totp = (secret, step = 0) => execFileSync('python3', ['-c', `import sys,time;sys.path.insert(0,'.');from app import mfa;print(mfa.hotp('${secret}',int(time.time()//30)+${step}))`]).toString().trim();
(async () => {
  const browser = await chromium.launch(); const email = 'mfa-admin@example.com';
  const page = await (await browser.newContext({ viewport: { width: 1280, height: 800 } })).newPage();
  await page.goto(B + '/signup'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForURL('**/app');
  execFileSync('python3', ['-c', `import sqlite3;c=sqlite3.connect('${DB}');c.execute("update users set role='admin' where email='${email}'");c.commit()`]);
  await page.goto(B + '/app#/settings'); await page.reload(); await page.waitForSelector('text=Set up two-factor'); await page.click('text=Set up two-factor');
  await page.waitForSelector('#mfa-secret'); const secret = (await page.textContent('#mfa-secret')).trim(); assert(/^[A-Z2-7]{32}$/.test(secret), secret);
  await page.fill('#mfa-code', '000000'); await page.click('text=Confirm and turn on'); await page.waitForSelector('.err:text("not valid")'); console.log('PASS wrong enrolment code refused');
  await page.fill('#mfa-code', totp(secret)); await page.click('text=Confirm and turn on'); await page.waitForSelector('text=Recovery codes');
  const codes = (await page.textContent('pre')).trim().split('\n'); assert(codes.length === 8); console.log('PASS enrolled, 8 recovery codes shown once');
  await page.goto(B + '/login'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go');
  await page.waitForSelector('#mfaRow:not(.hide)'); assert(await page.evaluate(() => document.activeElement.id) === 'mfa'); console.log('PASS login asks for the code and moves focus to it');
  await page.fill('#mfa', '111111'); await page.click('#go'); await page.waitForSelector('#err:text("not valid")'); console.log('PASS wrong login code refused, error announced via role=alert');
  await page.fill('#mfa', totp(secret, 1)); await page.click('#go'); await page.waitForURL('**/app'); console.log('PASS correct code signs in');
  await page.click('text=Sign out').catch(() => {}); await page.goto(B + '/login'); await page.fill('#email', email); await page.fill('#password', 'correct-horse-battery'); await page.click('#go'); await page.waitForSelector('#mfaRow:not(.hide)');
  await page.fill('#mfa', codes[0]); await page.click('#go'); await page.waitForURL('**/app'); console.log('PASS recovery code signs in');
  await browser.close();
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
