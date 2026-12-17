# Transactional account mail

- Author: Codex
- Contributors: Codex
- Requested by: Salil
- Created: 2026-12-16
- Last revised by: Codex
- Status: Draft

## Configuration

Set the public app origin explicitly through `JSHQ_PUBLIC_APP_URL`. Use HTTPS in production. Local Docker testing can use `http://localhost:8094`. The account link builder uses this deployment setting and does not use the request host. Installations without a relay can continue to share invitations manually. Set the origin for any instance that users reach from another machine.

Configure `JSHQ_TRANSACTIONAL_SMTP_HOST`, `JSHQ_TRANSACTIONAL_SMTP_PORT`, `JSHQ_TRANSACTIONAL_SMTP_USER`, `JSHQ_TRANSACTIONAL_SMTP_PASSWORD`, `JSHQ_TRANSACTIONAL_FROM`, and `JSHQ_TRANSACTIONAL_REPLY_TO` through deployment secrets and environment configuration. The relay must support STARTTLS. The public logo defaults to the transparent JSHQ logo on Ninjamonkey.dev and can be overridden with `JSHQ_TRANSACTIONAL_LOGO_URL`. User SMTP credentials continue to serve personal correspondence. Password reset tokens expire after 30 minutes by default. Set `JSHQ_PASSWORD_RESET_MINUTES` to a value from 5 to 120 to override it.

Brevo is the proposed production relay. Confirm that the account authorizes the proposed sender `notifications@ninjamonkey.dev`, that `support@ninjamonkey.dev` routes to an attended mailbox, and that quotas cover anticipated transactional traffic. Public DNS shows Brevo DKIM selector CNAMEs, a DMARC policy in monitoring mode, and Cloudflare Email Routing MX and SPF. Sender authorization and actual SPF, DKIM, and DMARC alignment require a controlled delivery and inspection of its Authentication-Results. Disable link tracking or rewriting on account messages and check that the reset URL fragment survives delivery. Do not put real invite or reset URLs into preview fixtures.

## Operations

The data volume contains `transactional.sqlite3`. The delivery table stores local message identifier, kind, account reference, creation time, attempt time, status, and sanitized error category. An SMTP submission means the relay accepted the message. Use the relay dashboard for downstream delivery and bounce status. Inspect only necessary columns using private administrative access:

```sql
SELECT kind, account, created, attempted, status, error
FROM delivery ORDER BY created DESC LIMIT 50;
```

Invitation resends reuse the original expiration, use recipient and global rate limits, and leave the manual sharing path available. The app makes one attempt per event and does not automatically retry ambiguous SMTP outcomes. An interrupted attempt can be diagnosed in the database and provider dashboard. Password reset requests can be repeated after the rate-limit window.

Account data, password hashes, and reset token digests are persisted in the data volume. A password change clears the reset record and increments that account’s session version in the same write. Back up the data volume as part of normal operations. The signup policy is configured independently from mail.

## Preview and follow-on integration

Run `python scripts/preview_transactional_email.py /tmp/jshq-mail-previews` for fictional HTML and text output. The account templates use inline styles and table layout. Actual Gmail desktop and mobile, Outlook, dark-mode, and image-blocked client delivery should be checked with a controlled recipient after the relay is authorized.

Billing template previews have no event triggers. Connect them once billing defines its events and entitlements, and avoid duplicating the provider’s receipts.

Existing operational notification sources include the ready-for-review digest in `main.py`, follow-up digests in `email_service.py`, auto-approval notifications in `auto_approve.py`, and inbox-scan notifications in `rejection_intake.py`. They currently rely on tenant-selected destinations. Moving those messages to the corporate relay requires verified notification destinations and a decision on preferences and frequency. Interview and submission outcome alerts should use the same controls when implemented. The account mail change does not alter user correspondence or activate optional notifications.
