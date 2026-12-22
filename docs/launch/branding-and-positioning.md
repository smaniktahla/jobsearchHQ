# Branding & Positioning Evaluation — JSHQ Commercial Launch

> **Status:** Decision-ready research brief for commercial launch (target: December 17, 2026)  
> **Scope:** Brand evaluation, alternative naming shortlist, DNS/RDAP domain verification, search competition scan, positioning architecture, and visual identity system.  
> **Note:** No domains have been purchased and no rebrand has been committed. The public marketing site centralizes all brand strings, domains, and URLs in [`marketing/brand.config.json`](../../marketing/brand.config.json) so switching names takes a single config edit and rebuild.

---

## 1. Executive Summary & Recommendation

**Bottom line: Keep "Job Search HQ (JSHQ)" as the working name during private beta if speed is paramount, but rebrand before public commercial GA.**

Live verification uncovered a **direct commercial naming collision**:
- **`jobsearchhq.app`** is already an active, competing job-search tracker + contact CRM + AI prompt workspace marketed to the exact same audience.
- **`jobsearchhq.com`** is already registered (Verisign RDAP `200`, resolves in DNS).
- **"Job Search HQ"** is also heavily indexed as a widely shared Notion database template, diluting organic search visibility and creating instant brand confusion.
- **`jshq.com`** is already registered, and the acronym "JSHQ" commonly reads as "JavaScript HQ" to technical audiences.

**Recommended top 3 rebrand candidates** (all verified `.com` available via Verisign RDAP `404`, no active `.app`/`.io`/`.ai` NS records, and zero active direct competitors):
1. **RoleTriage** (`roletriage.com`) — sharpest expression of intelligent scoring, filtering, and signal-over-noise triage.
2. **ShortlistDeck** (`shortlistdeck.com`) — elevated, executive command-center feel; pairs well with tailored documents and ready-to-apply approval queues.
3. **NextLaneHQ** (`nextlanehq.com`) — preserves "HQ" continuity while highlighting multi-lane / multi-pipeline job search management.

---

## 2. Incumbent Evaluation: Job Search HQ / JSHQ

| Dimension | Assessment |
|---|---|
| **Clarity** | High — immediately communicates the problem space. |
| **Category Risk** | Medium-High — reads like a generic content site, aggregator, or job board rather than an intelligent workflow workspace. |
| **Domain Status** | `jobsearchhq.com` **TAKEN** (RDAP 200, resolves); `jobsearchhq.app` **TAKEN** (active competing product); `jshq.com` **TAKEN** (RDAP 200). |
| **Search Competition** | **High** — direct commercial product at `jobsearchhq.app` + numerous "Job Search HQ" Notion templates rank on page 1. |
| **Trademark / Legal Defensibility** | **Low** — descriptive phrase ("Job Search") + common suffix ("HQ") + prior commercial use in the exact same software category. |
| **Verdict** | **Retire before paid commercial launch.** Safe as an internal/self-hosted repo identifier during transition, with centralized config ready to switch the moment a name is approved. |

---

## 3. Commercial Naming Shortlist (7 Alternatives)

All domain checks were performed on **2026-12-10** using read-only Verisign RDAP queries (`https://rdap.verisign.com/com/v1/domain/<domain>`) for `.com` and `dig +short NS` for `.app`, `.io`, and `.ai`. *(Note: `NO_NS` indicates no active nameservers in DNS; confirm final availability at a registrar before purchase.)*

| # | Candidate Name | Positioning Angle | `.com` (RDAP) | `.app` / `.io` / `.ai` (DNS NS) | Search Competition | Strengths | Watch-outs |
|---|---|---|---|---|---|---|---|
| 1 | **RoleTriage** | Intelligent scoring & prioritization engine | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low (no active SaaS product) | Instantly differentiates from job boards; owns the 0–10 rubric, deal-breaker cuts, and liveness checks. Memorable and verb-adjacent. | Slightly clinical/operational tone; works best for mid-to-senior pragmatic job seekers. |
| 2 | **ShortlistDeck** | Executive command deck for ready-to-apply shortlists | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Low (generic recruiting "shortlist decks" exist, no competing candidate SaaS) | Polished, premium SaaS feel; evokes dashboard + document deck + approval queue. | Two longer words (13 chars); less literal about multi-board search. |
| 3 | **NextLaneHQ** | Multi-lane career search command center | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low (no active product) | Bridges "HQ" heritage cleanly; spotlights multi-pipeline & resume-lane architecture (e.g., Leadership W-2 + Remote Contract). | "Lane" concept may need a 5-word subtitle on first glance. |
| 4 | **RolePipeline** | Structured pipeline & CRM for serious job seekers | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low as a brand name | Immediately understood by managers, engineers, and consultants; reinforces multi-pipeline & funnel tracking. | Descriptive compound; check trademark clearance before filing. |
| 5 | **JobSignalHQ** | Cut through job-board noise to high-fit roles | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low (no active product) | Strong anti-noise message; connects well to scoring rationales, red-flag detection, and closed-posting checks. | Slightly longer; "HQ" suffix is familiar but less distinctive than a coined word. |
| 6 | **CandidateDeck** | Candidate-first workspace (the antithesis of employer ATS) | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low | Clear buyer alignment: employers have an ATS, candidates get CandidateDeck. | Slightly broad ("candidate" is also used in HR-tech B2B tools). |
| 7 | **ShortlistOps** | Job-search operations & human-in-the-loop automation | **AVAILABLE** (`404`) | `NO_NS` / `NO_NS` / `NO_NS` | Very low | Natural fit for power users, multi-provider AI routing, and JobPilot / Agent API workflows. | "Ops" skews technical; may feel less approachable to non-tech job seekers. |

### Rejected Strong Candidates (Documented to Save Re-work)
- **RoleLanes** (`rolelanes.com` available, **rejected** due to direct competitor at `rolelane.ai`, an AI job-hunting platform).
- **RoleDeck**, **JobHelm**, **CareerHelm**, **RoleOps**, **JobCadence**, **RoleBench**, **RoleSignal**, **OfferLane**, **ApplyDeck**, **JobTriage**, **ShortlistHQ**, **SearchLedger** — all `.com` domains are already registered (Verisign RDAP `200`).

---

## 4. Positioning & Messaging Architecture

### Category Definition
**What it IS:** An intelligent, private job-search management workspace (command center) that pulls listings from job boards and company career sites, scores every role transparently against your background and pay targets, researches hiring contacts, drafts tailored Word documents, tracks follow-ups, and keeps you in full control before anything is submitted.

**What it is NOT:**
- Not another job board or aggregator selling your resume to recruiters.
- Not a spray-and-pray auto-apply bot that fires blind applications without your approval.
- Not a fragile spreadsheet or static Notion template that breaks once you track more than 30 roles.

### Positioning Statement
> For experienced professionals running a deliberate, multi-track job search, **[Brand Name]** is an intelligent job-search workspace that turns scattered listings into a scored, researched, ready-to-apply pipeline—combining multi-board search, transparent AI scoring (with your choice of AI provider), tailored Word resumes and cover letters, company contact research, and human-in-the-loop approval in one private workspace.

### Primary Target Segments
1. **Senior ICs, Managers, & Executives running multi-track searches** — e.g., pursuing full-time leadership roles while simultaneously screening remote contract engagements with separate resume lanes and compensation targets.
2. **Privacy-conscious & AI-literate professionals (BYO-AI / Self-hosters)** — users who want Anthropic, Gemini, OpenAI, or local Ollama models on their own terms without handing their career history to opaque data brokers.
3. **Structured, high-rigor job seekers transitioning from spreadsheets** — people who want transparent scoring rationales, posting-liveness checks, follow-up reminders, and auditable history.

### Core Messaging Pillars (100% Codebase-Verified)
1. **Multi-Source Discovery & Parallel Pipelines** — Search Indeed, LinkedIn, Google, Glassdoor, and ZipRecruiter via JobSpy, monitor direct company career sites, or capture roles by URL, paste, or Gmail LinkedIn alert intake. Run a primary search plus up to 5 additional scheduled pipelines with independent keywords, job types, work arrangements, resume lanes, and tracker views.
2. **Transparent 10-Point Fit Scoring (You Keep the Final Word)** — Every role is scored across Skills Match (0–4), Scope/Impact (0–3), Pay Alignment (0–2), and your manual Gut Interest (0–1), complete with keyword gaps, red flags, deal-breaker checks, manual score overrides, and full score history.
3. **Tailored Application Packages in Real `.docx`** — Upload up to three resume variants (Director, Base, Contract—customizable labels), apply your own Word layout template, add optional writing samples to guide tone, and generate tailored resumes plus three cover-letter variants (Direct, Consultative, Brief) as ready-to-send `.docx` files.
4. **Company Research, Network & Follow-Up Discipline** — Research target companies and contacts (via web search plus optional People Data Labs, Hunter, or Apollo API keys), optionally import a private LinkedIn connections CSV, check nightly whether postings are still open, scan Gmail for rejection emails (read-only), and manage 14-day follow-up reminders.
5. **Your AI Providers, Your Approval Gate, Your Data** — Split Fast and Strong tiers independently across Anthropic, Google Gemini, OpenAI (or compatible endpoints), and local Ollama. Nothing enters the Ready-to-Apply queue—or hands off to optional JobPilot / scoped Agent APIs—without explicit approval and verified files on disk.

---

## 5. Cohesive Visual Identity System

Designed to feel crisp, trustworthy, and seamlessly continuous with the live JSHQ web application (which supports both Light and Dark themes via `static/theme.js`).

### Color Palette
| Token | Light Mode (Primary Marketing Canvas) | Dark Mode (App Parity / Accent Band) | Role |
|---|---|---|---|
| **Canvas** | `#f8fafc` (Cool Alabaster) | `#0f1117` (Obsidian Ink) | Primary page background |
| **Surface** | `#ffffff` (Pure White) | `#1a1d27` (Slate Surface) | Cards, feature panels, nav |
| **Surface Subtle** | `#f1f5f9` (Soft Mist) | `#232736` (Elevated Slate) | Code blocks, table headers, callouts |
| **Border** | `#d8dee9` | `#2e3347` | Subtle 1px structural dividers |
| **Primary Ink** | `#0f172a` (Deep Navy Ink) | `#e1e4ed` (Crisp Mist) | Headings & primary copy (WCAG AAA on light) |
| **Muted Ink** | `#475569` (Slate 600) | `#9aa1b8` (Cool Gray) | Secondary copy (WCAG AA ≥ 4.5:1) |
| **Brand Cobalt** | `#1d4ed8` (Cobalt 700) / `#2563eb` | `#4f8ff7` (Sky Cobalt) | Primary CTA, links, active states |
| **Signal Emerald** | `#047857` (Emerald 700) | `#34d399` (Mint) | High scores (8–10), "Available", Ready badges |
| **Warm Amber** | `#b45309` (Amber 700) | `#fb923c` (Amber Glow) | Beta badges, interview/follow-up highlights |

### Typography
- **Display & UI Sans:** `'Inter', 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif` (zero render-blocking external font dependency by default; system-first with crisp metrics, tight `-0.025em` display tracking).
- **Monospace (API routes, Docker commands, rubric math):** `'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`.

### Voice & Tone Principles
- **Direct, honest, and specific.** Name the exact rubric weights, AI providers, file formats, and limits.
- **Zero hype or fabricated proof.** Never invent user testimonials, fake company logos, or unverified "3x more interviews" claims.
- **Transparent on status.** Explicitly distinguish **Available Now**, **Private Beta**, and **Planned** features.
- **Plain human language.** Avoid internal enum jargon (e.g., say "Full-time leadership roles" or "Primary track," never internal codes like `w2_sniper`).

---

## 6. Centralized Brand Configuration & 1-Command Rename Procedure

To keep commercial naming 100% configurable until Salil selects the final brand name, every marketing page, meta tag, canonical URL, social card (`assets/og-card.svg`), `404.html`, `sitemap.xml`, `robots.txt`, and JSON-LD block reads from a single file: [`marketing/brand.config.json`](../../marketing/brand.config.json).

### Configurable Fields (`marketing/brand.config.json`)
| Section | Keys | Controls |
|---|---|---|
| `brand` | `name`, `shortName`, `tagline`, `description`, `workingNameNotice`, `domain`, `siteUrl`, `copyrightHolder`, `license` | Header/footer brand marks, page `<title>` & meta descriptions, canonical URLs, `og-card.svg`, `404.html`, JSON-LD `SoftwareApplication`, and copyright notice |
| `urls` | `appBaseUrl`, `signInPath`, `setupPath`, `acceptInvitePath`, `apiDocsPath`, `githubRepoUrl`, `issuesUrl` | Sign-in / setup / invite / API doc CTAs (same-origin when `appBaseUrl` is `""`, or cross-origin e.g. `https://app.<brand>.com`), GitHub links, and Docker `git clone` / `cd` commands |
| `contact` | `betaEmail`, `supportEmail`, `privacyEmail`, `betaFormEndpoint` | Beta intake form `mailto:`/webhook target, Privacy Policy contact, Terms of Service contact, and `404.html` support link |
| `beta` | `statusLabel`, `cohortNote`, `targetLaunch` | Header status pill, hero & `og-card.svg` status badge |
| `analytics` | `provider`, `plausibleDomain`, `plausibleScriptSrc`, `cloudflareToken` | Pluggable privacy-first analytics (`"none"` by default, or `"cloudflare"` / `"plausible"`) |

### 1-Command Rename Procedure
Once the final commercial name and domain are approved (e.g., `RoleTriage` / `roletriage.com`):

1. **Edit one file:** Update `marketing/brand.config.json` with the chosen `brand.*`, `urls.*`, and `contact.*` values.
2. **Rebuild every static artifact in one command:**
   ```bash
   python3 marketing/build.py
   ```
   This regenerates all 7 indexable HTML pages (`index.html`, `features/`, `pricing/`, `faq/`, `beta/`, `privacy/`, `terms/`), the branded `noindex` `404.html`, `assets/og-card.svg`, `sitemap.xml`, and `robots.txt` into `marketing/dist/`.
3. **Verify zero stale references:**
   ```bash
   pytest -v tests/test_marketing_site.py
   ```

*(Optional follow-up after rename: refresh `docs/dashboard.png` and `docs/screenshot_search.png` from the updated demo app if the in-app sidebar wordmark is also renamed.)*
