# JSHQ Ingestion Pipeline Audit & Baseline (December 2026)

- **Repository:** `smaniktahla/jobsearchHQ` (branch `agy/ws-c-jshq-ingestion`, baseline commit `8e0981f`)
- **Audit date:** 2026-12-10 (UTC)
- **Audit mode:** Static codebase audit + read-only production telemetry snapshot (all user identifiers anonymized; zero mutations to production containers or data) + live single-request verification of public API contracts.
- **Compliance policy:** Strict adherence to permitted access methods only (official public ATS APIs, public JSON/RSS feeds, authorized REST APIs). No CAPTCHA bypass, no anti-bot/Cloudflare circumvention, no authentication bypass.

---

## 1. Executive Summary

JSHQ's job ingestion pipeline is heavily over-dependent on `python-jobspy` board scraping and manual/email LinkedIn capture. In live production (read-only snapshot across 8 accounts and >21,000 stored job records):

1. **Google Jobs has produced 0 jobs all-time** across every account. Google Search (`/search?udm=8`) returns an anti-bot JavaScript challenge redirect (`/httpservice/retry/enablejs`), which `python-jobspy==1.5.0` surfaces only as an opaque `"no job data returned"` error.
2. **Indeed stopped producing jobs on 2026-11-20** for both daily scheduled accounts — the exact day commit `c0a46e4e` upgraded `python-jobspy` from `1.1.82` to `1.5.0`. Root cause: `python-jobspy==1.5.0`'s Indeed GraphQL query intersects city radius (`location: {where: "Washington, DC", radius: 50}`) with strict remote filters (`attributes: DSQF7` + `MUST_NOT PAXZC`), causing Indeed's GraphQL API to return **0 results with no error**. Removing the city radius when `remote_only=True` immediately restores full Indeed remote results (10/10 jobs with full descriptions).
3. **LinkedIn scraping is heavily rate-limited (HTTP 429)** in daily scheduled runs, frequently failing description fetches and search pages with `response status code 429 (blocked: use a proxy)`, leaving LinkedIn email alerts as the only steady daily feed.
4. **ZipRecruiter fails with HTTP 307** redirects in `python-jobspy==1.5.0`, while **Glassdoor** works intermittently at low volume.
5. **Company career-site scraping (`company_site_search.py`)** has 0 configured sites on scheduled accounts and relies on brittle HTML scraping even for companies hosted on Greenhouse, Lever, or Ashby (which publish clean official JSON APIs).
6. **Observability & Scheduler Log Eviction Bug**: `scheduler.py:_save_run_log()` prunes logs by sorting `run_{user_id}_{timestamp}.json` alphabetically instead of by timestamp — causing an inactive user with an alphabetically later ID to evict all active users' daily run logs from `/app/data/scheduler_logs/`.
7. **Zero per-adapter health telemetry**: There is no persistent tracking of `last_successful_run`, structured failure classification, consecutive failures, duplicate rates, or job freshness by source.

---

## 2. Production Baseline Metrics (Read-Only Snapshot: 2026-12-10)

Aggregated read-only snapshot from the running JSHQ v2 instance (`python-jobspy==1.5.0`, `httpx==0.27.2`):

| Account (Anonymized) | Scheduled? | Active Jobs | Archived Jobs | Dedup Index Size | Thin JDs (<200 chars) | Last 7d Ingested | Last 30d Ingested |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Scheduled Account A** | Yes (daily) | 8,787 | 310 | 9,097 | 77 (0.85%) | 208 (`linkedin_email_alert`: 115, `jobspy_linkedin`: 93) | 1,174 (`jobspy_linkedin`: 464, `linkedin_email_alert`: 366, `jobspy_indeed`: 344) |
| **Scheduled Account B** | Yes (daily) | 1,778 | 8,798 | 5,265 *(49.8% coverage)* | 70 (0.66%) | 331 (`jobspy_linkedin`: 204, `linkedin_email_alert`: 127) | 2,076 (`jobspy_linkedin`: 1,271, `linkedin_email_alert`: 426, `jobspy_indeed`: 377, `url_scrape`: 2) |
| **Scheduled Account C** *(unconfigured terms)* | Yes (daily) | 0 | 0 | 0 | 0 | 0 *(evicted all 30 run logs)* | 0 |
| **On-Demand Accounts (5)** | No | 898 | 525 | 1,424 | 5 | 95 (`jobspy_indeed`: 49, `jobspy_linkedin`: 46 — single manual run on 2026-12-02) | 969 |

### Source Freshness & Duplicate Baseline (Scheduled Accounts A & B)

| Source | All-Time Count (A + B) | Last Seen (Account A) | Last Seen (Account B) | 7-Day Volume | Status |
| :--- | ---: | :--- | :--- | ---: | :--- |
| `jobspy_linkedin` | 7,928 | 2026-12-09 12:01 UTC | 2026-12-09 12:01 UTC | 297 | **Degraded** (frequent HTTP 429 on search & JD pages) |
| `jobspy_indeed` | 7,027 | **2026-11-20 12:11 UTC** | **2026-11-20 12:10 UTC** | **0** | **Broken** (silent 0 rows since `python-jobspy` 1.5.0 upgrade) |
| `linkedin_email_alert` | 4,662 | 2026-12-09 12:00 UTC | 2026-12-09 12:00 UTC | 242 | **Healthy** (thin metadata until URL refresh) |
| `jobspy_google` | **0** | Never | Never | **0** | **Blocked** (anti-bot JS challenge `/httpservice/retry/enablejs`) |
| `manual_paste` | 45 | 2026-04-10 | 2026-08-17 | 0 | **Healthy** (manual) |
| `url_scrape` | 11 | Never | 2026-11-21 | 0 | **Working** (site-dependent) |
| `company_site_*` | 0 *(scheduled)* | Never | Never | 0 | **Unused** (no structured ATS API support) |

### Duplicate Rate Baseline (Normalized URL & Title+Company)

- **Scheduled Account A** (9,097 jobs, 100% dedup index coverage): `0.00%` duplicate normalized URLs, `0.00%` duplicate `(title, company)`.
- **Scheduled Account B** (10,576 jobs, `5,265` dedup index entries — 49.8% coverage due to pre-index archived jobs): `366` duplicate normalized URLs (`3.46%`), `673` duplicate `(title, company)` (`6.36%`).
- **Posting Liveness Coverage**: Over 95% of stored jobs are `unchecked` (only scored >= `tracking_min_score` or approved jobs are checked nightly).

---

## 3. Existing Ingestion Adapter Inventory & Audit

| Component / Source | Module | Access Method | Status (Baseline) | Failure Modes | Rate Limiting / Retry | Data Completeness |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Indeed** (`jobspy_indeed`) | `jobspy_search.py` -> `python-jobspy` 1.5.0 | Mobile GraphQL API (`apis.indeed.com/graphql`) | **Broken for remote + city** | Silent 0 results when `is_remote=True` + city `location` set | None in JSHQ | High (full HTML->MD JD, pay, location, date) when query succeeds |
| **Google Jobs** (`jobspy_google`) | `jobspy_search.py` -> `python-jobspy` 1.5.0 | HTML scrape (`google.com/search?udm=8`) | **Blocked** | Anti-bot JS challenge (`/httpservice/retry/enablejs`); opaque `"no job data returned"`; trailing `" near "` bug when `location=""` | None | None (0 jobs ever ingested) |
| **LinkedIn** (`jobspy_linkedin`) | `jobspy_search.py` -> `python-jobspy` 1.5.0 | Guest search HTML endpoints | **Degraded** | HTTP 429 on search and individual JD fetches; ignores `is_remote` and `job_type` | `python-jobspy` random 3-7s page delay; no retry/backoff | Partial (descriptions often missing due to 429) |
| **Glassdoor** (`jobspy_glassdoor`) | `jobspy_search.py` -> `python-jobspy` 1.5.0 | GraphQL via TLS impersonation | **Working (low volume)** | Occasional 400/403 or empty location lookup | None in JSHQ | Moderate-High |
| **ZipRecruiter** (`jobspy_zip_recruiter`) | `jobspy_search.py` -> `python-jobspy` 1.5.0 | HTML scrape via TLS impersonation | **Blocked / Failing** | HTTP 307 redirects on search endpoint | None in JSHQ | None |
| **Company Career Sites** (`company_site_*`) | `company_site_search.py` | Best-effort HTML + JSON-LD + Phenom JSON | **Working (brittle)** | JS-rendered SPAs, bot blocks, unavailable placeholders; does not use official ATS APIs even for Greenhouse/Lever/Ashby URLs | None | Variable |
| **LinkedIn Email Alerts** (`linkedin_email_alert`) | `email_intake.py` | Gmail IMAP (`UNSEEN`) | **Healthy** | Requires Gmail app password; produces thin JDs requiring `jd_cleanup` refresh | N/A (IMAP) | Low initially (title/company/location/pay stub) |
| **LinkedIn Extension** (`linkedin_extension`) | `linkedin_intake.py` | Browser capture + Claude LLM parse | **Working** | Depends on Anthropic API balance; hardcoded `claude-sonnet-4-20250514` (bypasses `ai_router`) | N/A | High for selected job, thin for list |
| **Manual / URL / Email / Agent Intake** | `intake.py`, `main.py` | Direct POST / HTML fetch | **Working** | URL scrape fails on JS/login-walled portals | None | High for manual/agent; variable for URL scrape |

### Normalization, Dedup, and Pipeline Gaps Identified

1. **`market_lane` bug (`jobspy_search.py:331`)**: `MarketLane.CONTRACT if job_type_raw == "contract" else MarketLane.CONTRACT` sets every JobSpy job to `MarketLane.CONTRACT` regardless of whether it is `fulltime` or `contract`.
2. **Missing `ats_url` & `requisition_id` on JobSpy / company-site imports**: `storage.find_in_dedup_index()` supports matching on `ats_url` and `requisition_id`, but `jobspy_search.py` and `company_site_search.py` never populated `ats_url` (`job_url_direct`) or `requisition_id` on created `Job` objects.
3. **No expiration handling at ingest time**: Jobs with explicit ATS/API closing dates (`application_deadline`, `expiryDate`, `ApplicationCloseDate`) in the past were not filtered out before saving.
4. **No HTTP backoff/retry layer**: Direct HTTP calls in `company_site_search.py` had no retry/backoff for transient 429/5xx errors.
5. **Run log eviction bug (`scheduler.py:585-586`)**: `sorted(LOG_DIR.glob("run_*.json"), reverse=True)` sorts by filename prefix (`run_{user_id}_{timestamp}`), not timestamp, allowing one account's logs to evict all other accounts' logs.

---

## 4. Root-Cause Diagnosis: Indeed & Google Jobs

### 4.1 Indeed (`jobspy_indeed`) — Fixable Root Cause

- **Observed failure**: Production ingestion of Indeed jobs dropped to **0** immediately after `2026-11-20 12:11 UTC` for both scheduled accounts, while producing **zero errors** in `df.attrs["errors"]`.
- **Code-level root cause**:
  - Commit `c0a46e4e` (`2026-11-20 22:24 EST`) upgraded `python-jobspy` from `1.1.82` to `1.5.0`.
  - In `python-jobspy==1.5.0` (`jobspy/indeed/__init__.py:117-121, 153-155`), when `is_remote=True` AND `location` is non-empty (e.g. `"Washington, DC"`), the GraphQL query sends BOTH:
    - `location: {where: "Washington, DC", radius: 50, radiusUnit: MILES}`
    - `filters: [{keyword: {field: "attributes", keys: ["DSQF7"]}}, {keyword: {field: "attributes", keys: ["PAXZC"], match: MUST_NOT}}]`
  - Verified live reproduction matrix (`python-jobspy==1.5.0`, `country_indeed="USA"`):
    - `search_term="senior director data analytics"`, `location="Washington, DC"`, `is_remote=True`, `hours_old=24` -> **0 rows, 0 errors**
    - `search_term="senior director data analytics"`, `location=""`, `is_remote=True`, `hours_old=24` -> **10 rows, 0 errors**
    - `search_term="data engineering"`, `location="Washington, DC"`, `is_remote=True`, `hours_old=72` -> **0 rows, 0 errors**
    - `search_term="data engineering"`, `location=""`, `is_remote=True`, `hours_old=24` -> **10 rows, 0 errors**
    - `search_term="data engineering"`, `location="Washington, DC"`, `is_remote=False`, `hours_old=24` -> **10 rows, 0 errors**
- **Remediation implemented**:
  - For remote-only Indeed searches (`remote_only=True`), omit city-level `location` (pass `location=""`, keeping `country_indeed="USA"` for country scoping) so Indeed's GraphQL API returns nationwide remote listings instead of an empty city-radius intersection.
  - When `"indeed"` is requested alongside other JobSpy boards that still need `req.location` (e.g. LinkedIn/Glassdoor), split Indeed into its own query with `location=""` and merge results cleanly.
  - Classify silent 0-row Indeed responses under strict filters as `FailureCategory.EMPTY_FILTER_INTERSECTION` in adapter telemetry so silent regressions never go unnoticed again.

### 4.2 Google Jobs (`jobspy_google`) — Anti-Bot Blocked; Authorized API Path

- **Observed failure**: `0` jobs ingested all-time across all production accounts; every scheduled run logs `ERROR:jobspy.google:no job data returned`.
- **Verified live root cause**:
  - Direct HTTP `GET https://www.google.com/search?q=...&udm=8` returns HTTP 200 with a **JavaScript/anti-bot verification redirect**:
    `<meta content="0;url=/httpservice/retry/enablejs?sei=..." http-equiv="refresh">`.
  - The HTML contains neither `520084652` job JSON payloads nor the `jsname="Yust4d"` pagination cursor.
  - Additionally, `jobspy_search.py:185` had a query-formatting bug when `req.location` was blank: `f"{req.search_term}{remote_str} jobs near {req.location}"` emitted a dangling `" near "`.
- **Compliance & remediation implemented**:
  - **No anti-bot bypass**: We do NOT attempt headless browser spoofing, CAPTCHA solving, or JS-challenge circumvention.
  - Fixed the dangling `" near "` query string bug when `req.location` is empty.
  - Added clean failure classification: `google: no job data returned` / `enablejs` / `unusual traffic` is classified as `FailureCategory.ANTI_BOT_BLOCKED` with explicit remediation guidance in adapter telemetry and `/api/ingestion/health`.
  - Implemented an **authorized official REST adapter** (`SerpApiGoogleJobsAdapter`, `engine=google_jobs`) that automatically powers `"google"` whenever `SERPAPI_API_KEY` (env var) or `config.serpapi_api_key` is configured.
  - **Documented authorized alternatives for Google Jobs / Aggregated Listings**:
    - **SerpApi Google Jobs API** (`https://serpapi.com/google-jobs-api` — supported directly in this PR via `SERPAPI_API_KEY` / `config.serpapi_api_key`)
    - **JSearch (RapidAPI)** / **Adzuna API** (paid/freemium licensed aggregator APIs)
    - **Direct Public ATS APIs** (Greenhouse, Lever, Ashby) + **Public Remote Feeds** (Remotive, Arbeitnow, Himalayas) + **USAJOBS Official Federal API** — all implemented directly in this PR at **\$0 API cost**.

---

## 5. New Permitted Adapters & Shared Ingestion Architecture

To avoid inventing a competing architecture, all ingestion adapters now share a unified interface under `ingestion/` integrated directly into `jobspy_search.run_search()`, `company_site_search.py`, `scheduler.py`, and `main.py`:

| Adapter (`req.sites` name) | Endpoint / Contract | Access Type | Cost / Auth | Target Segments |
| :--- | :--- | :--- | :--- | :--- |
| `greenhouse` | `https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true` | Official public ATS JSON API | Free, no auth | Enterprise tech, Data/BI, AI/DevOps, Defense/GovTech (configurable company list) |
| `lever` | `https://api.lever.co/v0/postings/{company}?mode=json` | Official public ATS JSON API | Free, no auth | Enterprise tech, GovTech/Contracting, AI/Autonomous (configurable company list) |
| `ashby` | `https://api.ashbyhq.com/posting-api/job-board/{company}?includeCompensation=true` | Official public ATS JSON API | Free, no auth | AI, Data/BI, Cloud/DevOps, Modern SaaS (configurable company list) |
| `remotive` | `https://remotive.com/api/remote-jobs` | Official public JSON feed | Free, no auth | Remote software, data, DevOps, product |
| `arbeitnow` | `https://www.arbeitnow.com/api/job-board-api` | Official public JSON feed | Free, no auth | Remote & international tech/engineering/data |
| `himalayas` | `https://himalayas.app/jobs/api` | Official public JSON feed | Free, no auth | Remote tech, leadership, data, AI, DevOps (with structured salary & expiry dates) |
| `usajobs` | `https://data.usajobs.gov/api/search` | Official US Federal REST API | Free official API key (`USAJOBS_API_KEY` + `USAJOBS_USER_AGENT`) | US Federal IT, Data, Cyber, Engineering |
| `google_serpapi` (and `google` when key set) | `https://serpapi.com/search.json?engine=google_jobs` | Authorized REST API | Paid/free-tier `SERPAPI_API_KEY` | Aggregated Google Jobs index |

Additionally, `company_site_search.py` now automatically detects Greenhouse, Lever, and Ashby career URLs and queries their official JSON APIs directly instead of scraping HTML.

---

## 6. Reliability, Observability & Dedup Improvements

- **Shared HTTP retry/backoff (`ingestion/http_client.py`)**: Exponential backoff with jitter for transient `429` and `5xx` responses (honoring `Retry-After`), fail-fast on `401`/`403`/`404`/`410` and anti-bot challenges.
- **Failure classification (`FailureCategory`)**: Deterministic categorization (`none`, `anti_bot_blocked`, `rate_limited`, `auth_required`, `empty_filter_intersection`, `upstream_error`, `network_timeout`, `parse_error`, `config_error`, `unknown`) with actionable remediation hints.
- **Persistent per-adapter health (`ingestion/health.py`)**: Tracks `last_successful_run`, `last_run_at`, `last_failure_category`, `consecutive_failures`, `total_fetched/created/duplicates`, `duplicate_rate`, `avg_duration_ms`, per-source freshness (`hours_since_last_job`, 24h/7d/30d counts, thin-JD rate), and dedup index coverage.
- **Health & adapter discovery endpoints (`main.py`)**:
  - `GET /api/ingestion/health` (user session)
  - `GET /api/ingestion/adapters` (user session)
  - `GET /api/agent/ingestion/health` (`X-API-Key` agent monitoring)
- **Expiration & attribution**: Past-deadline listings (`application_deadline`, `expiryDate`, `ApplicationCloseDate`) are skipped before persistence; every imported job records `source`, `ats_url`, `requisition_id`, and human-readable source attribution in `notes`.
- **Scheduler log retention fix (`scheduler.py`)**: Sorts run logs by timestamp/mtime rather than filename prefix so no user's logs evict another user's history.
