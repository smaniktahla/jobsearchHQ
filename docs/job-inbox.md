# Job Opportunity Inbox engineering record

- Author: Codex
- Contributors: ChatGPT (original handoff), Codex (implementation and integration)
- Requested by: Salil
- Created: 2026-12-17
- Last revised by: Codex
- Status: Synthetic staging only. Live ingress and production deployment have no approval.

## What a tester can do

Enable Job Inbox in a disposable account, register a fictional sender and deliver the supplied examples. Review is the default. A tester can opt into importing clear matches, correct a title or employer, import selected jobs, report junk, delete inbox items, remove a sender, pause or rotate the address. Jobs survive inbox deletion. Use Paste JD to complete an incomplete description and choose Score explicitly. This build cannot receive real email. It contains no mailbox connector, automatic forwarding rule, reply path or paid provider dependency.

## ADR 1 — keep raw mail outside the application

The offline relay owns the synthetic envelope and test verdict. A one-shot parser container reads only bytes on stdin, emits JSON and exits. The harness adds the trusted recipient, sender, verdict, event key and fingerprint separately. JSHQ authenticates the bounded report before validating it, then commits only validated fields or a receipt. This moves parsing ahead of the durable application queue and eliminates a raw spool. A future real relay must hold responsibility for retries until JSHQ commits. It must check sender and recipient policy before parsing, isolate its signing identity from the parser, limit abusive traffic, and never infer identity from parsed content.

The synthetic endpoint accepts POST at /internal/inbound-email/synthetic only. X-Inbox-Time is Unix seconds within five minutes. X-Inbox-Signature is hex HMAC-SHA256 over the ASCII timestamp, a dot and the exact body bytes. The maximum report is 512 KiB. See Report and Card in inbox_api.py for the closed schema and scripts/inbox_fixture.py for a runnable signed example. No message field can select a tenant, approve a review, modify settings or invoke a tool. Acknowledgment 204 covers accepted reports, replays and permanent policy discards. Treat 503 and connection failures as retryable with the original event ID. Never expose this test route to public traffic.

## ADR 2 — queue and write coordination

SQLite WAL stores messages and candidate records with composite tenant keys. A messages row is also its import queue entry. The worker claims a 120-second lease, rechecks it before each write, and commits per candidate. It makes at most three automatic attempts with exponential delay and jitter. An authenticated retry of a transient dead letter moves remaining items through review. Pause holds outstanding work. Rotation immediately changes the lookup for new reports. Sender removal drops outstanding deliveries for that route. A receipt deletion leaves the event tombstone to prevent recreation.

The app serializes the final dedup check and save with a POSIX lock shared across cooperating processes. Existing manual, agent, search, company-site and capture writers recheck before inserting. Deliberate imports with skip_existing disabled remain possible. The index includes archived jobs and reconstructs missing entries from job files. A saved import key reconciles an interrupted save before acknowledgment. The two stores rely on replay for recovery. Verify filesystem lock semantics, durability, cache invalidation, backup consistency and throughput on the intended volume. SQLite currently serializes writers during the final filesystem check. Do not add worker replicas until measured.

## ADR 3 — provider evaluation

Reserve a dedicated inbound subdomain only after approval. Do not change root or outbound MX, SPF, DKIM or DMARC. No live provider, domain, credentials or plan were tested or selected. The following comparison uses published documentation.

| Candidate | Evidence | Economics and decision |
| --- | --- | --- |
| Cloudflare Email Routing and Worker | The [handler contract](https://developers.cloudflare.com/email-service/api/route-emails/email-handler/) distinguishes envelope recipient and sender. Its authentication guidance requires preserving header order and checking the first trusted result at Cloudflare MX. A combined header lookup is unsafe. | [Inbound routing](https://developers.cloudflare.com/email-service/platform/pricing/) is listed as unlimited on Workers Free. Evaluate Worker CPU, queue, storage and retry charges separately. First candidate for a controlled experiment. Validate isolated [DNS setup](https://developers.cloudflare.com/email-service/get-started/route-emails/) before changing records. |
| Brevo | [Inbound parsing](https://developers.brevo.com/docs/inbound-parse-webhooks) documents RCPT TO recipients separately from To. [Webhook authentication](https://developers.brevo.com/docs/secured-webhooks) supports configured headers. | Confirm plan access, price, actual inbound webhook authentication, authoritative sender verdict, retention and attachment exposure. Existing outbound use supplies no evidence of those guarantees. |
| Amazon SES receipt rules | [Receipt metadata](https://docs.aws.amazon.com/ses/latest/dg/receiving-email-notifications-contents.html) distinguishes matched envelope recipients and includes authentication and scanning verdicts. | [Published list pricing](https://aws.amazon.com/ses/pricing/) includes $0.10 per 1,000 inbound messages plus $0.09 per 1,000 incoming chunks. Include region, object storage and compute in a real quote. |

A domain authentication pass alone does not establish that the verified person forwarded a message. Before choosing a provider, use controlled, consented Gmail and Outlook accounts to compare direct forward, automatic forwarding, forwarded attachment, forged display headers, duplicate authentication headers, distinct envelope and visible recipients, multiple recipients, bounce and spam outcomes. Record redacted verdicts, order, ARC handling, authoritative recipient, provider event identity, retry schedule, retention, deletion and processing region. Reject automatic import when identity cannot be established. Test provider outages and signed relay key rotation before connecting a real domain.

Defer automatic forwarding. Let users create narrow sender rules themselves after authenticated setup. Never follow a confirmation link or accept a forwarding request from a received message. Evaluate Gmail and Outlook read scopes, consent, review requirements, token revocation, refresh-token protection and cost separately. No OAuth scope is requested in this implementation.

## Threat model and open gates

| Boundary | Controls exercised | Required before live use |
| --- | --- | --- |
| Account and alias | Current authenticated identity, same-origin mutation header, explicit allowlist, 192-bit random alias seed, derived address, hashed lookup, one-use 15-minute synthetic code. | Implement genuine branded outbound sender verification, reauthentication for sensitive changes, key separation and rotation, deletion for all identity providers. The fixture code demonstrates state transitions only. |
| Relay | Reserved .invalid aliases, signed and timed reports, no tenant parameter, unique event ID and tenant fingerprint, bounded queues and counters. | Provider-specific verified identity, TLS, trusted edge limits including invalid signatures and IPs, abuse telemetry, repeatable provider retry tests, secret rotation and independent review. |
| Parser | Network disabled, no credentials, mounts or Docker socket, non-root UID, read-only root, dropped capabilities, CPU, memory, process and time limits. One MiB input, 128 KiB decoded text, 30 parts, depth four. No binary extraction, nested mail or attachment support. | Run a dedicated restricted relay with enforced egress and bounded output. Validate evasive inputs, parser maintenance, upstream spam and malware handling. There is no antivirus guarantee. |
| Content | Text-only rendering, conservative URL validation, no automatic link visits, no model tools. Only explicitly labeled LinkedIn cards with stable IDs and no description qualify for automatic import. Other templates need review. | Validate consented templates, phishing defenses, downstream job views, CSV export, AI routing and prompt-injection resistance. Do not enable automatic scoring or enrichment. |
| Jobs | Mail links are kept out of normal URL fetchers. Snippets stay out of raw_jd. Scheduled processing, bulk score-all and auto-approval exclude inbox jobs. Explicit scoring uses the existing scores quota. | Validate per-lane entitlements and opt-in before any background scoring. PR #91 defines scores, resumes and cover_letters, with no extraction bucket. Extraction makes zero AI calls. |
| Retention | No raw MIME in SQLite. Sender summaries and candidate details expire at 14 days, receipts and replay keys at 30, counters at 90. User deletion clears the inbox registry. Imported jobs follow normal job retention. | Approve terms, encrypted at-rest storage, backup expiry and incident-access audit. WAL and backup erasure require separate operational checks. Expiration runs during processing and reads. Run maintenance separately if the feature is disabled for a long period. |

## Run and observe in disposable staging

Use the application development dependencies and Docker on the test host. Only the offline harness invokes Docker. Do not give the application access to the Docker socket. Run from the repository root.

```sh
scripts/test_inbox_sandbox.sh
python scripts/smoke_inbox.py
python -m pytest -q
python -m pytest -q tests/test_job_inbox_ui.py
```

The smoke test uses its own temporary data directory, synthetic identity and in-process HTTP client. For interactive testing set JSHQ_DATA_DIR to a separate disposable directory, JSHQ_INBOX_MODE to synthetic, JSHQ_INBOX_USERS to the comma-separated staging user IDs and JSHQ_INBOX_SECRET to a fresh random secret of at least 32 bytes. Keep those values consistent between app and harness. Start the application on an isolated local staging network. Enable the inbox and request a code for tester@example.test. Run the following commands with the staging identity, entering the first result into the signed-in UI before delivering the digest.

```sh
python scripts/inbox_fixture.py "$STAGING_UID" code
python scripts/inbox_fixture.py "$STAGING_UID" digest
python scripts/inbox_fixture.py "$STAGING_UID" review
python scripts/inbox_fixture.py "$STAGING_UID" blocked
python scripts/inbox_fixture.py "$STAGING_UID" junk
```

The scheduler polls every three seconds. Refresh the inbox. The harness uses the same fixed examples across runs, so repeat deliveries exercise replay handling. Changing the synthetic secret invalidates derived addresses. Rotate each test address after a secret change.

JSHQ_INBOX_MESSAGES, JSHQ_INBOX_CANDIDATES, JSHQ_INBOX_IMPORTS and JSHQ_INBOX_QUEUE can lower the respective ceilings of 10 messages per UTC day, 20 cards per message, 50 imports per UTC day and 200 outstanding messages globally. Aggregate counts and oldest queued age are available to an authenticated administrator at GET /api/admin/job-inbox/metrics. Monitor retries and dead letters. Latency percentiles, alert routing, upstream abuse counters and operator incident workflow remain open.

## Verification and rollback

The original staging run passed 389 tests. The [functional validation report](job-inbox-validation.md) records the subsequent 32-message synthetic comparison against 1434835, quota tests, current regression totals and remaining gaps. The browser module skipped in the application virtual environment and ran separately with Playwright and Chromium, passing both desktop and mobile checks. The Docker smoke run delivered the same two-job digest twice, a review item, junk and a blocked message. Four receipts resulted. Two automatic jobs and one reviewed job remained after inbox deletion. Tests also exercise invalid signatures, unverified senders, replay, tenant isolation, partial failures, retries, quotas, expiry, archived jobs and cooperating concurrent writers. The browser checks use intercepted responses. These are synthetic functional results. Extraction accuracy, junk false positives and unknown-template frequency on representative real mail are unmeasured.

Before any live pilot obtain consented redacted examples, independent security sign-off and explicit owner approval for external transfers, production changes, credentials, cost and DNS. Measure the handoff's proposed 95% extraction target and require every mandatory security, tenant and idempotency check to pass. Verify backups and a restore in isolation first. Preserve the ubuntu-box local main.py robots and sitemap edit through the established stash, pull and pop process, inspect conflicts and back up data before any approved rebuild. Verify application health, sign-in, invitations and resets.

For rollback stop provider routing first if installed, disable JSHQ_INBOX_MODE and restart the app. Hold or revoke aliases, ensure queue work has stopped and preserve the SQLite volume and imported jobs. Restore a compatible image only after checking additive fields survive writes. Do not restore over current tenant data. Continue the approved purge policy for held records and backups.
