# Product Launch Readiness & Deployment Runbook — JSHQ Commercial Launch

> **Workstream:** Workstream A — JSHQ Commercial Launch (P0)  
> **Target Launch:** December 17, 2026  
> **Branch:** `agy/ws-a-jshq-marketing-site`  
> **Companion Doc:** [`docs/launch/branding-and-positioning.md`](branding-and-positioning.md)

---

## 1. Product Requirements Reconciliation (Codebase Audit)

Every launch requirement was reconciled directly against the current repository state so marketing copy and beta onboarding make zero unverified claims.

| Requirement | Codebase Status | Verified Implementation | Gaps / Launch Actions |
|---|---|---|---|
| **Multi-lane search & resume lanes** | **Implemented** | Primary scheduled search + up to 5 `ScheduledSearchTrack` additional pipelines (`models.py:526`, `scheduler.py`). Three customizable resume lanes (`director`, `base`, `contract` in `lanes.py`) with scorer recommendation + per-job manual override. | Ready for launch. Additional pipelines always enforce manual JobPilot approval. |
| **Independent pipeline dashboards** | **Partial (Tracker-level)** | Tracker view includes a **Pipeline dashboard** selector (`#filter-pipeline` in `static/index.html:310`) with live per-pipeline summary (`#pipeline-dashboard-summary`) filtering primary vs. each additional pipeline. | Top-level Dashboard view (`#view-dashboard`) aggregates funnel/stats across all pipelines. Either document Tracker pipeline views as the per-track dashboard (done on marketing site) or add a pipeline switcher to `#view-dashboard` post-beta. |
| **Job-type filtering** | **Implemented** | `SearchJobType = Literal["", "fulltime", "contract", "parttime"]` (`models.py:523`), exposed in both **Search Boards** (`#search-jobtype`) and **Settings → Job Search & Automation** (primary + each additional pipeline). | Ready for launch. Note clearly that company-site searches and email intake are not filtered by this board setting. |
| **Pricing & commercial billing** | **Not Implemented (Planned)** | No Stripe/billing/subscription module exists. Core repo is MIT-licensed; hosted instances run per-user isolated storage with BYO AI & people-search API keys. | Marketing site launches transparently as **MIT Self-Hosted ($0)** + **Invite-Only Hosted Private Beta ($0 during beta)**, with commercial paid tiers explicitly labeled **Planned**. |
| **In-app feedback** | **Implemented (Optional)** | `feedback.py` (`POST /api/feedback`, `GET /api/feedback/mine`, `GET /api/feedback/status`) + Help drawer UI with screenshot capture & black-box redaction canvas. Activated when both `ATQ_TICKETS_URL` and `ATQ_TICKETS_TOKEN` are set. | Ensure `ATQ_TICKETS_URL` and `ATQ_TICKETS_TOKEN` are configured on the hosted staging/beta container (coordinate with Workstream F). |
| **API documentation** | **Implemented** | FastAPI auto-generates OpenAPI schema at `/openapi.json`, Swagger UI at `/docs`, and ReDoc at `/redoc`, plus route & scope reference in `README.md` (management vs. rotatable executor `X-API-Key` scopes). | Decide before public GA whether `/docs` and `/redoc` should stay public or be gated/documented on a separate docs host. |
| **Interview detection** | **Partial** | `POST /api/jobs/{job_id}/parse-confirmation` (`main.py:2134`) detects `is_interview_request` on pasted confirmation emails and advances `APPLIED → INTERVIEW`. Nightly read-only Gmail IMAP scan (`rejection_intake.py`) matches `REJECTION_PHRASES` deterministically and surfaces `INTEREST_PHRASES` (interview/offer-sounding mail) in the summary without auto-mutating job status. | Marketing copy accurately states both behaviors and lists automated inbox-to-interview status promotion as **Planned**. |
| **Invite & onboarding flow** | **Implemented (Invite-only)** | First-run admin bootstrap at `/setup` (protected by `JSHQ_SETUP_TOKEN` when set), admin-generated 7-day one-time invite links (`invites.py`, `/accept-invite`), first-login setup wizard (`onboarding_completed`), local scrypt auth + optional OIDC SSO. | No public self-service `/register` endpoint yet. Marketing CTAs route existing users to `/auth/login`, self-hosters to Docker + `/setup`, and hosted beta prospects to `/beta/` invite request. |
| **Visual assets & screenshots** | **Partial** | `docs/dashboard.png` and `docs/screenshot_search.png` are clean demo-tenant captures and are shipped on the marketing site. | `docs/screenshot_tracker.png` and `docs/screenshot_detail.png` still display the retired `W2 Sniper` badge; `docs/company-research.png` has redaction bars (excluded from public site). Recapture tracker/detail screenshots from `scripts/seed_demo.py` before GA. |

---

## 2. Local Build, Preview & Validation

All marketing site tooling uses Python 3 standard library only (zero Node/npm build dependencies).

### Build Static Site
```bash
python3 marketing/build.py
```
Outputs 7 statically generated indexable HTML pages (`index.html`, `features/`, `pricing/`, `faq/`, `beta/`, `privacy/`, `terms/`), a branded `<meta name="robots" content="noindex">` `404.html` page, `sitemap.xml`, `robots.txt`, and `assets/` (including `og-card.svg`) into `marketing/dist/`.

### Local Preview (Standalone Static)
```bash
python3 marketing/preview.py --port 8095
# Open http://127.0.0.1:8095/
```

### Local Preview (Integrated FastAPI Container Mode)
```bash
JSHQ_MARKETING_ROOT=1 python3 main.py
# Unauthenticated GET /      -> marketing landing page
# Authenticated   GET /      -> workspace app (static/index.html)
# Always          GET /app   -> workspace app (static/index.html)
# Public pages    GET /welcome, /features/, /pricing/, /faq/, /beta/, /privacy/, /terms/
```
*(Default behavior when `JSHQ_MARKETING_ROOT` is unset: `GET /` continues to serve `static/index.html` directly, preserving 100% backwards compatibility for existing deployments and self-hosters.)*

### Automated Verification
```bash
pytest -q tests/test_marketing_site.py
```
Validates:
- Fresh build reproducibility via `marketing/build.py`
- Brand config centralization (no stale placeholder domains, emails, or brand names leak into ANY generated HTML page, `404.html`, `og-card.svg`, `sitemap.xml`, or `robots.txt` when config is swapped in a temporary build test)
- Branded `404.html` page (`noindex`, excluded from `sitemap.xml`, accessible landmarks, recovery links to `/`, `/features/`, `/beta/`, and `/faq/`)
- Semantic HTML5 landmarks (`<header>`, `<nav>`, `<main>`, `<footer>`), single `<h1>` per page, non-empty `alt` attributes on content images
- Unique page `<title>` and `<meta name="description">`, canonical URLs, Open Graph & Twitter tags
- Valid `sitemap.xml` and `robots.txt` (including private route `Disallow` directives)
- Valid JSON-LD (`SoftwareApplication` and `FAQPage`)
- Zero broken internal links or missing local asset files
- Zero retired jargon (`w2_sniper` / `Sniper`) or fabricated testimonials/claims
- FastAPI `marketing_site.py` route registration and root-flag toggle behavior

---

## 3. Staging & Production Deployment Procedures

Designed to align cleanly with **Workstream F's shared hosting and Cloudflare infrastructure model**.

### Option A — Recommended Commercial Split (Cloudflare Pages + App Origin)
Best for commercial launch performance, zero-downtime static edge caching, and clean separation between marketing and authenticated app workloads:

1. **Pre-deploy brand & URL config** (`marketing/brand.config.json`):
   - Set `brand.name`, `brand.shortName`, `brand.domain`, `brand.siteUrl` (e.g., `https://roletriage.com`)
   - Set `urls.appBaseUrl` to the hosted app origin (e.g., `https://app.roletriage.com`)
   - Set `contact.betaEmail`, `contact.supportEmail`, `contact.privacyEmail`, and optional `contact.betaFormEndpoint` (e.g., Cloudflare Worker / ticket webhook)
   - Optionally enable privacy-first analytics (`analytics.provider`: `"cloudflare"` or `"plausible"`)
2. **Deploy static marketing site to Cloudflare Pages**:
   - **Repository:** `smaniktahla/jobsearchHQ`
   - **Production branch:** `main` (preview branches auto-built for PRs / staging)
   - **Build command:** `python3 marketing/build.py`
   - **Build output directory:** `marketing/dist`
   - **Custom domain:** Apex domain (`<brand>.com`) + `www.<brand>.com` -> 301 redirect to apex
3. **App origin (`app.<brand>.com`)**:
   - Continue running the FastAPI Docker container behind Cloudflare Tunnel / reverse proxy (coordinated with Workstream F)
   - Set `JSHQ_SETUP_TOKEN` on fresh installs; configure `ATQ_TICKETS_URL` & `ATQ_TICKETS_TOKEN` if enabling in-app feedback
   - If using OIDC SSO across multiple hostnames, add `app.<brand>.com` to `oidc_extra_hosts` in `data/system_config.json` and register `https://app.<brand>.com/auth/callback` at the IdP
4. **Post-deploy smoke checks**:
   - `curl -sI https://<brand>.com/` -> `200 OK`, `content-type: text/html`
   - `curl -s https://<brand>.com/robots.txt` -> contains `Sitemap: https://<brand>.com/sitemap.xml`
   - `curl -s https://<brand>.com/sitemap.xml` -> lists all 7 canonical URLs
   - Click `Sign in` -> lands on `https://app.<brand>.com/auth/login` with HTTP 200
   - Verify Open Graph preview & JSON-LD with Rich Results Test / social card validator

### Option B — Single-Host Staging / All-in-One Container
Useful for staging validation before DNS split or single-domain deployments:
1. Keep `urls.appBaseUrl: ""` in `marketing/brand.config.json` (same-origin links to `/auth/login`, `/setup`, `/accept-invite`).
2. Run `python3 marketing/build.py` before building the Docker image (or bake into `Dockerfile` build step if adopting single-host long term).
3. Set `JSHQ_MARKETING_ROOT=1` in the container environment.
4. Verify:
   - Unauthenticated `GET /` serves the marketing landing page
   - Authenticated `GET /` (with valid `jshq_session` cookie) serves `static/index.html`
   - `GET /app` always serves `static/index.html`
   - `GET /auth/login`, `GET /api/*`, `GET /setup`, `GET /accept-invite` behave identically to baseline

---

## 4. Search Console & SEO Launch Checklist

1. **Before switching DNS live:**
   - Replace placeholder `jobsearchhq.example` values in `marketing/brand.config.json` with the final production domain and rebuild.
   - Confirm `robots.txt` disallows `/api/`, `/auth/`, `/setup`, `/accept-invite` and points to the live `https://<domain>/sitemap.xml`.
2. **At launch:**
   - Add domain property in **Google Search Console** via Cloudflare DNS TXT verification.
   - Submit `https://<domain>/sitemap.xml` in Search Console and request indexing for `/`, `/features/`, `/pricing/`, `/faq/`, and `/beta/`.
   - Validate structured data (`SoftwareApplication` and `FAQPage`) via Google Rich Results Test.
   - Verify Cloudflare Web Analytics (if chosen) emits zero invasive cookies and does not block First Contentful Paint.
3. **Post-launch (Week 1):**
   - Check Search Console coverage & Core Web Vitals (static HTML + ~22 KB CSS + ~9.5 KB deferred JS targets sub-1s LCP).
   - Recapture `screenshot_tracker.png` and `screenshot_detail.png` from latest demo tenant to expand visual showcase.

---

## 5. Rollback Procedures

| Scenario | Rollback Steps | Expected Recovery Time |
|---|---|---|
| **Bad marketing deploy on Cloudflare Pages** | In Cloudflare Pages → Deployments, select the previous green deployment and click **Rollback to this deployment**. | < 30 seconds |
| **Issue with single-host root routing (`JSHQ_MARKETING_ROOT=1`)** | Unset `JSHQ_MARKETING_ROOT` (or set to `0`) in container `.env` / Compose override and restart container (`docker compose up -d`). `GET /` immediately reverts to `static/index.html`. | < 15 seconds |
| **Regression in container image** | Re-deploy previous tagged Docker image or `git revert` the merge commit on `main` and rebuild. Zero database migrations are involved (file-based JSON storage untouched). | 1–3 minutes |

---

## 6. Cross-Workstream Dependencies & Approvals Needed

### Dependencies
- **Workstream C (`agy/ws-c-jshq-ingestion`):** No code-level dependency or file conflict (Workstream A did not touch any job scrapers, adapters, or ingestion modules; `main.py` edit is strictly isolated to the bottom 15 lines). If Workstream C adds new job board sources before Dec 17, update the board list in `marketing/build.py` and rebuild.
- **Workstream F (Shared Hosting / Cloudflare):** Needs Cloudflare Pages project setup (or Cloudflare Tunnel routing for Option B), apex + `app.` DNS records once Salil selects the final brand/domain, and `ATQ_TICKETS_URL` / `ATQ_TICKETS_TOKEN` provisioning for hosted beta feedback.

### Decisions Requiring Salil's Approval
1. **Brand & Domain Selection:** Confirm whether to rebrand before Dec 17 GA (strongly recommended due to active direct competitor at `jobsearchhq.app`; top available `.com` picks: **RoleTriage**, **ShortlistDeck**, **NextLaneHQ**) and approve domain purchase.
2. **Deployment Topology:** Confirm **Option A** (Cloudflare Pages apex + `app.` subdomain — recommended) vs. **Option B** (single-host container with `JSHQ_MARKETING_ROOT=1`).
3. **Beta Intake Handling:** Confirm contact email addresses (`beta@`, `support@`, `privacy@`) and whether beta signup submissions should post to a Cloudflare Worker / ticket webhook (`betaFormEndpoint`) or stay email-draft/mailto for the initial private cohort.
4. **Analytics Choice:** Keep analytics off (`"none"`, default) or enable cookieless Cloudflare Web Analytics / Plausible.
