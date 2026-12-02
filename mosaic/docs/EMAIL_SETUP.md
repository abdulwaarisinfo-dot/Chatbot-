# E-mail setup (status: the sender is IMPLEMENTED and TESTED LOCALLY against a stand-in for smtplib; NOT VERIFIED with a real provider or domain)
Mosaic sends account verification and password-reset mail only. Without working mail, nobody can verify an account (production refuses to start without `SMTP_URL` while verification is required).

1. Pick a transactional provider with an SMTP endpoint (Resend, Brevo, Postmark, Amazon SES, Mailgun all qualify; several have a free tier far above what a beta needs). Use a **sending subdomain** such as `mail.yourdomain.com`.
2. Add the DNS records the provider gives you: **SPF**, **DKIM** (CNAME/TXT) and a **DMARC** record (start with `v=DMARC1; p=none; rua=mailto:you@yourdomain.com`, tighten to `quarantine` after a clean week). Without these, verification mail lands in spam.
3. Set `SMTP_URL`:
   - STARTTLS (port 587): `smtp://USER:PASSWORD@smtp.provider.com:587`
   - implicit TLS (port 465): `smtps://USER:PASSWORD@smtp.provider.com:465`
   - Percent-encode `@ : /` in USER or PASSWORD (`@`→`%40`, `:`→`%3A`, `/`→`%2F`).
   `MAIL_FROM=Mosaic <no-reply@mail.yourdomain.com>` (domain must match the authenticated one).
4. Test from the running app: sign up with an address you own and confirm the message arrives in the inbox (not spam), with working link. Check the log for `mail_failed`.
5. Watch bounces and complaints in the provider's dashboard; Mosaic does not process bounce webhooks (known gap).

Certificates are verified and STARTTLS is mandatory: a downgrade is an error, not a plaintext send.
