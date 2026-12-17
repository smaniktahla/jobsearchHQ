# JSHQ — Inbound Email Transport R&D and Staging Integration

Author: Claude (Claude Code on AI1)
Status: R&D complete, staging code provided, **no production deployment, no live DNS changes, no paid subscriptions, no real external email sent**
Reference implementation this builds on top of (unmodified): `codex/job-inbox` branch — `inbox_api.py`, `inbox_store.py`, `inbox_parser.py`, `Dockerfile.inbox-parser`, `scripts/test_inbox_sandbox.sh`, `scripts/smoke_inbox.py`, `docs/job-inbox.md`. That branch is **not yet merged to `main`** as of this writing; this transport work is additive on top of it and does not depend on it being merged first (it is reviewable independently, but `scripts/test_relay_sandbox.sh` in this PR can only run once `inbox_parser.py` / `Dockerfile.inbox-parser` exist on the branch it runs against).

## 1. Provider comparison and estimated operating costs

| | Cloudflare Email Routing + Workers | Brevo Inbound Parse | Amazon SES (for completeness, per Codex's ADR3) |
|---|---|---|---|
| Base routing/forwarding cost | **Free**, unlimited, on any Cloudflare plan incl. commercial domains. No Workers Paid requirement just to route/forward. | Free tier exists; webhook delivery itself is free, but inbound parsing is typically bundled with a paid Brevo transactional plan tier — exact current inbound-specific pricing not independently confirmed; verify before relying on a number. | Pay-per-message (receiving is ~$0.10/1,000 messages + S3/Lambda costs for any processing); no free tier for receiving. |
| Worker/compute cost | Free for the `email()` handler itself. Workers Paid ($5/mo) only needed for (a) sending to arbitrary non-verified recipients, or (b) Queues-based async retry (see §4/§7 below). | N/A — Brevo does the parsing server-side; no compute to provision. | Lambda invocation costs, typically negligible at low volume but non-zero. |
| Authenticated transport w/ replay protection | **Yes, achievable.** Cloudflare attests its own SPF/DKIM/DMARC verdict via `ARC-*` headers before the Worker runs; the Worker→relay hop in this design adds our own HMAC+timestamp signing (mirroring `inbox_api.py`'s existing pattern). | **No, not natively.** Brevo's inbound webhook offers only a static shared-secret header, Basic Auth, or IP allowlist — no per-message signature, no timestamp, no replay window. This is a materially weaker starting point for the "authenticated transport with replay protection" security requirement. | SES supports SNS-signed notifications (has its own signature scheme) but is a heavier integration (S3 + SNS + Lambda) for a feature this size. |
| Quotas / limits | 25 MiB inbound message size, SMTP-level, rejected before the handler fully runs. No documented malware/attachment scanning beyond Cloudflare's built-in anti-spam (Area 1-derived) — don't assume content scanning. | Brevo's inbound size/attachment limits were **not independently confirmed** in this research pass — flagged, do not state as fact without a follow-up check against Brevo's current docs. | 40 MB message size (SES-side); well-documented. |
| Dynamic per-tenant addressing | **Partially.** Catch-all routing rules are **apex-domain only** — not available on a subdomain. A subdomain supports only `literal` (exact-address) rules, automatable via the Rules API, but that means provisioning one rule per tenant address rather than a true wildcard. No documented hard cap on rule count was found; only a 30-domain-per-zone cap for Email Routing+Sending combined. | Brevo inbound parsing is typically per-configured-domain/pattern via its own webhook routing config — tenant-specific addressing would need the same per-address provisioning approach, done inside Brevo. | SES supports catch-all per *verified domain* without the apex restriction Cloudflare has, but the rest of the stack (S3, Lambda, bounce handling) is considerably heavier to stand up for this feature's scope. |
| Durable retry if JSHQ is down | `message.setReject()` is a **hard 5xx bounce** (confirmed from Cloudflare's own docs) — it cannot induce sender-side retry. Durable retry requires **Cloudflare Queues** (Workers Paid): store the message, ack immediately, retry asynchronously with Cloudflare's at-least-once delivery + configurable `max_retries`. | Brevo's own retry/backoff behavior on webhook delivery failure was **not independently confirmed** — flagged for follow-up before being relied upon. | SES + SNS + SQS gives mature retry/DLQ semantics out of the box, at the cost of more infrastructure. |
| Forwarding verification (Gmail/Outlook) | N/A at the Cloudflare layer — this is about end users setting up mail-client-side auto-forwarding into our inbound address, which is a separate concern from the provider. See §8. | Same — provider-independent. | Same — provider-independent. |
| **Recommendation** | **Primary candidate.** Free at this scale, gives genuine authenticated-transport primitives, and its two real limitations (apex-only catch-all, hard-bounce-only reject) are both addressable in the architecture below without touching DNS beyond a dedicated subdomain. | **Fallback candidate only** if Cloudflare becomes unworkable for some unforeseen reason — but its lack of native replay protection means it would need the *same* HMAC-wrapping work Cloudflare already gets for free, for strictly worse guarantees. | Not recommended for this task's scope — correct choice for a much higher-volume or more infra-mature deployment, overkill here. |

**Estimated operating cost at current/expected JSHQ Job Inbox volume: $0/month**, provided durable async retry (Queues) is *not* enabled — which matches this task's "no paid subscriptions" constraint. If durable retry via Queues is later judged necessary, the incremental cost is Workers Paid's $5/month flat fee (includes a large included request allowance); that decision is deferred, not made here (see §9).

## 2. Recommended transport architecture

```
Real inbound email
   │
   ▼
Cloudflare Email Routing  (dedicated inbound subdomain — e.g. inbound.jobsearchhq.example.com;
   │                        root MX/SPF/DKIM/DMARC and Brevo's outbound config untouched)
   ▼
Cloudflare Email Worker   (transport/worker/worker.js)
   - recipient pattern match (literal-rule addresses; no true wildcard subdomain catch-all — see §1/§4)
   - size cap via message.rawSize / stream cap
   - reads Cloudflare's own ARC-Authentication-Results verdict (never a bare Authentication-Results header)
   - HMAC-signs (JSHQ_RELAY_SECRET) raw bytes + envelope, forwards to the relay over HTTPS
   - on relay/JSHQ outage: fails closed (permanent reject) unless a Queues retry path is later enabled
   ▼
transport/relay_service.py   (NEW standalone service — the ONLY component with Docker socket access)
   - verifies the Worker's HMAC + replay window
   - invokes the EXISTING, UNMODIFIED sandboxed parser container
     (Dockerfile.inbox-parser / inbox_parser.py, same docker run flags as scripts/test_inbox_sandbox.sh)
   - builds a Report matching inbox_api.py's existing Report/Card schema exactly
   - signs it with JSHQ_INBOX_SECRET and POSTs to the EXISTING, UNMODIFIED
     POST /internal/inbound-email/synthetic endpoint
   ▼
inbox_api.py's synthetic ingress → inbox_store.accept()   (UNTOUCHED — zero lines changed)
```

**Zero changes to `main.py`, `inbox_api.py`, `inbox_store.py`, `inbox_parser.py`, or `Dockerfile.inbox-parser`.** The entire deliverable is two new components (a Worker and a relay service) that produce exactly the signed HTTP request the existing synthetic endpoint already accepts. This satisfies "do not modify the core email parser or duplicate Codex's work" literally: nothing is modified, and nothing is duplicated — Codex's parser, store, and ingress validation are reused as-is.

**Why the JSHQ app process never touches Docker:** `scripts/test_inbox_sandbox.sh` states the standing rule directly — *"never grant the app Docker access."* `main.py`'s FastAPI process having Docker socket access would be a major privilege-escalation surface (Docker socket access is effectively host root). The relay is a deliberately separate, minimal process for exactly this reason, matching the role the offline test harness already plays today for synthetic fixtures.

**Known architectural constraint carried over from Codex's work, not fixed by this task (out of scope):** `inbox_store.accept()`'s alias lookup is a SHA-256 digest of the full recipient address string, and `inbox_store.address()` hardcodes the `@inbox.example.invalid` domain. Until that is made configurable for a real domain, the **synthetic `.invalid`-style addressing convention is what any real pipeline must still produce** to have `store.accept()` recognize it. This PR's recipient pattern (`jobs-...@inbound.staging.invalid`) is deliberately in that same spirit. **A real domain cutover requires a separate, explicitly-approved change to `inbox_store.py`'s addressing — flagged here as a dependency for a future task, not attempted in this one.**

## 3. Staging-ready integration code (this PR)

- `transport/relay_service.py` — the relay service (FastAPI). Receives the Worker's signed payload, runs the existing sandboxed parser, builds and submits a signed `Report`.
- `transport/worker/worker.js` — the Cloudflare Email Worker.
- `transport/worker/wrangler.toml.example` — config **template only**; never applied to a real account/zone as part of this task. Secrets are documented as Worker secret bindings (`wrangler secret put`), never as plaintext.
- `tests/test_relay_service.py` — mocked unit tests (Docker and the JSHQ HTTP call both mocked); 7/7 passing, runnable anywhere without Docker or a live JSHQ instance.
- `scripts/test_relay_sandbox.sh` — a real-Docker smoke test that builds and runs the actual unmodified parser sandbox container and exercises `run_parser()`/`build_report()` against it, mirroring `scripts/test_inbox_sandbox.sh`'s invocation byte-for-byte. **This script requires `inbox_parser.py` and `Dockerfile.inbox-parser`, which exist only on the unmerged `codex/job-inbox` branch — it cannot run against `main` until that branch merges.** It was written and reviewed against that branch's exact contract but not executed in this session, since running it would require checking out code from an unmerged branch this task is explicitly not meant to modify or depend on.

No JS test harness (Miniflare/`wrangler dev`) was run against `worker.js` in this session — standing up `wrangler`/Miniflare was judged out of proportion to a template-only Worker with no live zone to test against; the Worker's logic is instead exercised conceptually against Cloudflare's documented `email()` handler contract (`message.to`, `message.from`, `message.raw`, `message.rawSize`, `message.setReject()`) and against `relay_service.py`'s matching signature scheme, which *is* unit-tested. If `wrangler dev`/Miniflare is wanted, that is a cheap, fast follow-up once a staging Cloudflare account exists.

## 4. DNS change plan (**not applied**)

No DNS records have been created or changed. This is a written plan for future, separately-approved execution:

1. Add a dedicated subdomain, e.g. `inbound.jobsearchhq.example.com`, under the zone already managed (presumably on Cloudflare or delegable to it).
2. Enable Cloudflare Email Routing **on that subdomain only** — this adds Cloudflare's required MX + routing-verification TXT records to the subdomain, not the root.
3. **Before committing**, run `dig TXT jobsearchhq.example.com` and `dig TXT inbound.jobsearchhq.example.com` to confirm Cloudflare's setup did not also write or merge a root-level SPF record — Cloudflare's own documentation is ambiguous/contradictory on this point for routing-only (non-sending) setups. If a root SPF/DMARC mutation is detected, stop and resolve before proceeding; this is the one step in Cloudflare's own UI flow that could violate "no disruption to existing Brevo transactional email" if not checked.
4. Do not add `[[send_email]]`/outbound sending configuration from Cloudflare at all — JSHQ's outbound stays on Brevo, unchanged.
5. Provision literal (exact-address) routing rules per tenant address on the subdomain via the Email Routing Rules API, since catch-all is apex-only (§1/§5). This is automatable but is per-address, not a single wildcard rule.
6. Point the subdomain's routing rules at the `jshq-inbound-relay-staging` Worker.

**This plan is not executed by this PR.** Executing it requires a domain/zone decision this task is not authorized to make.

## 5. Security configuration and secret-management requirements

- **Two independent HMAC secrets**, not one: `JSHQ_RELAY_SECRET` (Worker ↔ relay) and `JSHQ_INBOX_SECRET` (relay ↔ JSHQ's existing endpoint, already required by `inbox_api.py`). This isolates the relay's own signing identity from the parser/app boundary, per `docs/job-inbox.md` ADR1's "isolate its signing identity from the parser."
- `JSHQ_RELAY_SECRET` is set via `wrangler secret put JSHQ_RELAY_SECRET` on the Worker side and as a relay-service environment variable on the JSHQ-host side — **never committed to the repo**, never placed in `wrangler.toml`.
- No new public unauthenticated application ingestion endpoint is created: `transport/relay_service.py`'s `/relay/inbound` is reachable only from the Worker (should be deployed behind an allowlist/Cloudflare Tunnel, not exposed on the public internet directly — documented in `wrangler.toml.example`'s `RELAY_BASE_URL` comment).
- Neither the Worker nor the relay trusts arbitrary email-supplied headers: the Worker reads only Cloudflare's own `ARC-Authentication-Results` (never a bare `Authentication-Results`), and the relay trusts only its own HMAC-verified envelope, never anything inside the raw MIME bytes it hands to the (unmodified, already-hardened) parser.
- No persistent raw-email storage anywhere in this new code: the Worker holds raw bytes in memory only for the duration of one `email()` invocation; the relay holds them in memory only for the duration of one HTTP request; nothing is written to disk by either component.
- Logging in `relay_service.py` is limited to HTTP status codes/exceptions already surfaced by FastAPI's error responses — no raw email content or secret values are logged. Any future added logging must redact recipient/sender addresses and must never log raw MIME bytes, mirroring `docs/job-inbox.md`'s "Redacted operational logging" requirement.
- Bounded retries: with Queues disabled (current staging template), there is no retry amplification risk since a failed delivery is a single permanent reject, not a loop. If Queues is enabled later, `max_retries` must be set explicitly (template already shows `max_retries = 5`) to bound retry amplification.

## 6. End-to-end validation plan

1. **Unit level (done in this PR):** `pytest tests/test_relay_service.py` — signature validation, replay rejection, size cap, parser-timeout handling, and Report-schema conformance, all against mocks. 7/7 passing today.
2. **Sandbox level (ready, blocked only on `codex/job-inbox` merging):** `scripts/test_relay_sandbox.sh` — real Docker, real unmodified parser container, proving `run_parser()`/`build_report()` produce a schema-correct Report from a real sandboxed parse.
3. **Synthetic-ingress level (no new code needed):** once both the above pass, point `transport/relay_service.py`'s `JSHQ_INBOX_BASE_URL` at a JSHQ instance running with `JSHQ_INBOX_MODE=synthetic` and a test `JSHQ_INBOX_SECRET`/`JSHQ_INBOX_USERS`, and run `scripts/smoke_inbox.py`-style assertions but sourced from a POST through the relay instead of a canned fixture — this proves the full relay→existing-ingress handoff without needing any real domain.
4. **Worker level (local):** `wrangler dev` or Miniflare against `worker.js`, feeding a synthetic raw email on a mocked `email()` invocation, asserting the correct outbound `fetch()` call shape (not yet run in this session — flagged as a fast follow-up, see §3).
5. **Staging domain level (future, requires approval):** once a dedicated inbound subdomain is approved and DNS-configured per §4, send a small number of real test emails from controlled test accounts (not arbitrary public inboxes) to a staging-only tenant address, and verify the full pipeline end-to-end. **Not performed in this task per "no real external email transfers without approval."**
6. **Gmail/Outlook forwarding verification (future, staging-domain level):** when testing a real user's mail-client auto-forward into the inbound address, expect Gmail to require a one-time click-through confirmation link (no non-interactive API alternative exists) and expect Microsoft 365 tenants to frequently block external auto-forwarding outright by default (`550 5.7.520 Access denied...` NDR to the *original sender*, not visible to us) — this is a real per-tenant limitation to document in user-facing setup instructions, not a bug in this transport. Per `docs/job-inbox.md`'s own ADR3 guidance, **never auto-click a forwarding-confirmation link found in a received message** — a human/test-account action only.

## 7. Rollback procedure

1. Disable the Worker's route (or delete the route binding) in the Cloudflare dashboard/`wrangler.toml` — stops new mail from reaching the Worker immediately. No JSHQ-side change needed for this step alone.
2. Stop/undeploy `transport/relay_service.py` — the relay has no persistent state of its own (nothing is written to disk), so stopping it is immediately safe; no data migration or cleanup is required.
3. JSHQ's existing `/internal/inbound-email/synthetic` endpoint, `inbox_store.py`'s tables, and all of Codex's existing code are **entirely untouched** by this feature, in both the running and rolled-back states — there is nothing to revert on that side.
4. Brevo's outbound transactional email configuration is never touched by any component in this design, so no rollback step is needed there at all.
5. If a dedicated inbound subdomain's DNS was ever actually applied (future state, not this task), rollback is: remove the Email Routing rules/Worker route from the subdomain, then optionally remove the subdomain's Cloudflare-added MX/TXT records — the root domain's MX/SPF/DKIM/DMARC were never touched in step order, so no root-level rollback is ever needed if §4's subdomain-only plan was followed.

## 8. Open items / explicitly deferred (not in this task's scope)

- Making `inbox_store.py`'s recipient-domain addressing configurable for a real (non-`.invalid`) domain — needed before any real tenant can receive mail at a real address; a change to Codex's code, deliberately not made here.
- Deciding whether Cloudflare Queues (Workers Paid, $5/mo) is worth enabling for durable async retry, vs. accepting that a JSHQ outage during this task's staging phase causes senders to receive a permanent bounce. Left as an explicit decision for the task owner, not defaulted to "spend money" by this PR.
- Running `wrangler dev`/Miniflare against `worker.js` locally (fast, no live zone needed) — not done in this session, flagged as a good next increment.
- Any real Cloudflare account signup, zone creation, subdomain DNS record, or live test email — all explicitly out of scope per this task's constraints and not performed.
