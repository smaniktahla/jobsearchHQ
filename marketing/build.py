#!/usr/bin/env python3
"""Static site generator for the config-driven public marketing website.

Zero third-party dependencies (Python 3 stdlib only). Reads `marketing/brand.config.json`
and builds complete, crawler-friendly static HTML, branded `404.html`, CSS, JS, SVG assets
(including `og-card.svg`), `sitemap.xml`, and `robots.txt` into `marketing/dist/`.

Usage:
    python3 marketing/build.py
"""

from __future__ import annotations

import datetime as dt
import html
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPO_ROOT = ROOT.parent
CONFIG_PATH = ROOT / "brand.config.json"
SRC_DIR = ROOT / "src"
DIST_DIR = ROOT / "dist"


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def esc(value: str) -> str:
    return html.escape(str(value), quote=True)


def app_url(cfg: dict, path_key: str) -> str:
    base = (cfg["urls"].get("appBaseUrl") or "").rstrip("/")
    path = cfg["urls"].get(path_key, "")
    return f"{base}{path}"


def canonical_for(cfg: dict, route: str) -> str:
    site = cfg["brand"]["siteUrl"].rstrip("/")
    if route == "/":
        return f"{site}/"
    return f"{site}{route}"


def repo_dirname(cfg: dict) -> str:
    repo_url = (cfg["urls"].get("githubRepoUrl") or "").rstrip("/")
    slug = repo_url.rsplit("/", 1)[-1] if "/" in repo_url else ""
    if slug.endswith(".git"):
        slug = slug[:-4]
    return slug or "jobsearchHQ"


def analytics_snippet(cfg: dict) -> str:
    a = cfg.get("analytics") or {}
    provider = (a.get("provider") or "none").strip().lower()
    if provider == "plausible" and a.get("plausibleDomain"):
        src = esc(a.get("plausibleScriptSrc") or "https://plausible.io/js/script.js")
        dom = esc(a["plausibleDomain"])
        return f'<script defer data-domain="{dom}" src="{src}"></script>'
    if provider == "cloudflare" and a.get("cloudflareToken"):
        token = esc(a["cloudflareToken"])
        return (
            '<script defer src="https://static.cloudflareinsights.com/beacon.min.js" '
            f'data-cf-beacon=\'{{"token": "{token}"}}\'></script>'
        )
    return "<!-- Analytics disabled (privacy-first default; configure marketing/brand.config.json to enable) -->"


def software_jsonld(cfg: dict) -> dict:
    b = cfg["brand"]
    return {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": b["name"],
        "alternateName": b["shortName"],
        "applicationCategory": "BusinessApplication",
        "operatingSystem": "Web, Docker (Linux, macOS, Windows)",
        "description": b["description"],
        "url": canonical_for(cfg, "/"),
        "license": "https://opensource.org/licenses/MIT",
        "offers": [
            {
                "@type": "Offer",
                "name": "Self-Hosted Open Source (MIT)",
                "price": "0",
                "priceCurrency": "USD",
                "availability": "https://schema.org/InStock",
            },
            {
                "@type": "Offer",
                "name": "Hosted Private Beta (Invite-Only)",
                "price": "0",
                "priceCurrency": "USD",
                "availability": "https://schema.org/LimitedAvailability",
            },
        ],
    }


def faq_entries(cfg: dict) -> list[dict]:
    name = cfg["brand"]["name"]
    short = cfg["brand"]["shortName"]
    return [
        {
            "q": f"Is {name} another job board?",
            "a": (
                f"No. {name} is a private job-search workspace. It pulls listings from boards you already use "
                "(Indeed, LinkedIn, Google, Glassdoor, and ZipRecruiter via JobSpy), company career sites, "
                "pasted descriptions, URLs, and forwarded LinkedIn job alert emails—then helps you score, "
                "research, tailor documents, and track follow-ups in one place."
            ),
        },
        {
            "q": "Which AI providers are supported, and do I have to pay for a specific model?",
            "a": (
                f"{short} supports Anthropic (Claude), Google Gemini, OpenAI (or any OpenAI-compatible server), "
                "and local Ollama endpoints. You configure a Fast tier (scoring, metadata, research) and a Strong "
                "tier (tailored resumes, cover letters, outreach drafts) independently using your own API keys "
                "or local hardware."
            ),
        },
        {
            "q": f"Does {short} automatically submit applications without asking me?",
            "a": (
                "No. A job only enters the Ready-to-Apply queue after it scores at least 5/10, has verified "
                "tailored resume and cover letter .docx files on disk, is still an open posting, and receives "
                "explicit approval. Additional scheduled search pipelines always require manual approval."
            ),
        },
        {
            "q": "How do multi-lane resumes and additional search pipelines work?",
            "a": (
                "You can upload up to three distinct resumes with custom labels and descriptions. "
                "The scorer recommends the best lane for each role, and you can override it for any job. "
                "Alongside your primary daily search, you can create up to five additional job pipelines. "
                "Each pipeline can have its own keywords, job type, work arrangement, and resume lane. "
                "You can filter jobs by pipeline in the Tracker."
            ),
        },
        {
            "q": "What happens to my resume, profile, and job data?",
            "a": (
                "In a self-hosted Docker deployment, all data lives locally in your ./data directory as JSON and "
                "Word files—no external database or third-party tracker. In Hosted Private Beta, each user has an "
                "isolated per-user data directory. When you run AI scoring or document generation, only the job "
                "and profile context needed for that task is sent to the AI provider you chose."
            ),
        },
        {
            "q": "How does the optional Gmail integration work?",
            "a": (
                "Gmail integration is completely optional. If configured, you can send application emails over SMTP, "
                "poll a dedicated LinkedIn Job Alerts label via IMAP, and run a read-only nightly inbox scan that "
                "deterministically flags clear rejection emails on already-applied jobs while summarizing "
                "interview-sounding mail without automatically changing interview statuses."
            ),
        },
        {
            "q": "How much does it cost?",
            "a": (
                f"The self-hosted version of {name} is MIT-licensed and free to run with Docker Compose (you only "
                "cover any cloud AI or people-search API usage you choose to configure, or $0 with local Ollama). "
                "The hosted workspace is currently in free, invite-only Private Beta; commercial pricing tiers "
                "will be announced transparently before general availability."
            ),
        },
        {
            "q": "Can I connect JobPilot or my own automation agent?",
            "a": (
                "Yes. The Agent API uses X-API-Key authentication with two scopes: a management key and a "
                "rotatable executor key. Executors can read the ready queue, download .docx packages, and report "
                "application outcomes or posting evidence while being blocked (HTTP 403 + audit log) from "
                "management-only routes."
            ),
        },
    ]


def faq_jsonld(entries: list[dict]) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": item["q"],
                "acceptedAnswer": {"@type": "Answer", "text": item["a"]},
            }
            for item in entries
        ],
    }


def render_og_svg(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    tagline = esc(b["tagline"])
    short_raw = str(b["shortName"])
    short = esc(short_raw)
    domain = esc(b["domain"])
    status_raw = str(cfg["beta"]["statusLabel"])
    status = esc(status_raw.upper())
    pill_w = max(150, len(status_raw) * 11 + 36)
    pill_cx = 72 + pill_w // 2
    footer_x = min(340, 104 + max(96, len(short_raw) * 15 + 32))
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630" role="img" aria-label="{name} social preview">
  <defs>
    <linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0%" stop-color="#0f172a"/>
      <stop offset="55%" stop-color="#172554"/>
      <stop offset="100%" stop-color="#1e3a8a"/>
    </linearGradient>
  </defs>
  <rect width="1200" height="630" fill="url(#g)"/>
  <circle cx="1040" cy="110" r="240" fill="#2563eb" opacity="0.16"/>
  <circle cx="140" cy="560" r="220" fill="#34d399" opacity="0.12"/>
  <rect x="72" y="64" width="{pill_w}" height="38" rx="19" fill="#fbbf24" opacity="0.18" stroke="#fbbf24" stroke-opacity="0.55"/>
  <text x="{pill_cx}" y="89" text-anchor="middle" fill="#fde68a" font-family="Inter, -apple-system, sans-serif" font-size="16" font-weight="700" letter-spacing="1">{status}</text>
  <text x="72" y="210" fill="#ffffff" font-family="Inter, -apple-system, sans-serif" font-size="68" font-weight="800" letter-spacing="-1.5">{name}</text>
  <text x="72" y="278" fill="#bfdbfe" font-family="Inter, -apple-system, sans-serif" font-size="34" font-weight="600">{tagline}</text>
  <text x="72" y="360" fill="#cbd5e1" font-family="Inter, -apple-system, sans-serif" font-size="24">Multi-board &amp; company search  ·  Transparent 0–10 fit scoring</text>
  <text x="72" y="400" fill="#cbd5e1" font-family="Inter, -apple-system, sans-serif" font-size="24">Tailored Word (.docx) resumes &amp; cover letters  ·  BYO AI &amp; human approval</text>
  <rect x="72" y="480" width="1056" height="82" rx="14" fill="#0f172a" fill-opacity="0.6" stroke="#60a5fa" stroke-opacity="0.35"/>
  <text x="104" y="530" fill="#34d399" font-family="JetBrains Mono, monospace" font-size="22" font-weight="700">{short}</text>
  <text x="{footer_x}" y="530" fill="#e2e8f0" font-family="Inter, -apple-system, sans-serif" font-size="21">Anthropic · Gemini · OpenAI · Ollama</text>
  <text x="1096" y="530" text-anchor="end" fill="#93c5fd" font-family="JetBrains Mono, monospace" font-size="20">{domain}</text>
</svg>
"""


def render_layout(
    cfg: dict,
    *,
    route: str,
    title: str,
    description: str,
    body_html: str,
    jsonld_items: list[dict] | None = None,
    robots: str = "index, follow",
    include_canonical: bool = True,
) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    copyright_holder = esc(b.get("copyrightHolder") or b["name"])
    status = esc(cfg["beta"]["statusLabel"])
    canon = esc(canonical_for(cfg, route))
    og_url = canon if include_canonical else esc(canonical_for(cfg, "/"))
    canonical_tag = f'  <link rel="canonical" href="{canon}">\n' if include_canonical else ""
    og_img = esc(canonical_for(cfg, "/assets/og-card.svg"))
    sign_in = esc(app_url(cfg, "signInPath"))
    github_url = esc(cfg["urls"]["githubRepoUrl"])

    nav_items = [
        ("/", "Overview"),
        ("/features/", "Features"),
        ("/pricing/", "Pricing & Beta"),
        ("/faq/", "FAQ"),
        ("/beta/", "Beta Access"),
    ]

    nav_links_html = "\n".join(
        f'          <li><a href="{href}"'
        + (' aria-current="page"' if href == route else "")
        + f">{esc(label)}</a></li>"
        for href, label in nav_items
    )

    mobile_links_html = "\n".join(
        f'        <li><a href="{href}"'
        + (' aria-current="page"' if href == route else "")
        + f">{esc(label)}</a></li>"
        for href, label in nav_items
    )

    jsonld_html = "\n".join(
        f'  <script type="application/ld+json">{json.dumps(obj, ensure_ascii=False)}</script>'
        for obj in (jsonld_items or [])
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
{canonical_tag}  <meta name="robots" content="{esc(robots)}">
  <meta name="theme-color" content="#1d4ed8">
  <link rel="icon" type="image/svg+xml" href="/assets/favicon.svg">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="{name}">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{og_url}">
  <meta property="og:image" content="{og_img}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="{esc(title)}">
  <meta name="twitter:description" content="{esc(description)}">
  <meta name="twitter:image" content="{og_img}">
  <script>
    (function(){{
      try {{
        var s = localStorage.getItem('jshq-theme') || 'system';
        var t = (s === 'light' || s === 'dark') ? s : (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
        document.documentElement.setAttribute('data-theme', t);
      }} catch (e) {{}}
    }})();
  </script>
  <link rel="stylesheet" href="/assets/styles.css">
  {jsonld_html}
  {analytics_snippet(cfg)}
</head>
<body>
  <a class="skip-link" href="#main-content">Skip to main content</a>

  <header class="site-header" role="banner">
    <div class="container header-inner">
      <a class="brand-link" href="/">
        <img class="brand-mark" src="/assets/favicon.svg" alt="" width="32" height="32">
        <span>{name}</span>
        <span class="brand-beta-pill">{status}</span>
      </a>

      <nav aria-label="Primary navigation">
        <ul class="nav-links">
{nav_links_html}
        </ul>
      </nav>

      <div class="header-actions">
        <button type="button" id="theme-toggle" class="theme-btn" aria-label="Toggle color theme" aria-pressed="false">☾</button>
        <a class="btn btn-ghost btn-sign-in" href="{sign_in}">Sign in</a>
        <a class="btn btn-primary" href="/beta/">Join Beta</a>
        <button type="button" id="mobile-menu-btn" class="mobile-menu-btn" aria-label="Open menu" aria-expanded="false" aria-controls="mobile-nav">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
            <line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/>
          </svg>
        </button>
      </div>
    </div>

    <nav id="mobile-nav" class="mobile-nav" aria-label="Mobile navigation" hidden>
      <ul>
{mobile_links_html}
      </ul>
      <div class="mobile-nav-actions">
        <a class="btn btn-secondary" href="{sign_in}">Sign in to workspace</a>
        <a class="btn btn-primary" href="/beta/">Request Beta Access</a>
      </div>
    </nav>
  </header>

  <main id="main-content" tabindex="-1">
{body_html}
  </main>

  <footer class="site-footer" role="contentinfo">
    <div class="container">
      <div class="footer-grid">
        <div>
          <a class="brand-link" href="/">
            <img class="brand-mark" src="/assets/favicon.svg" alt="" width="28" height="28">
            <span>{name}</span>
          </a>
          <p class="lead" style="font-size:0.9rem;margin-top:12px;">
            Intelligent, private job-search management. Discover roles across boards and company career sites,
            score fit transparently, prepare Word documents, and stay in control before you apply.
          </p>
          <p style="font-size:0.8rem;color:var(--text-muted);margin-top:10px;">
            {esc(b["workingNameNotice"])}. Core software is {esc(b["license"])}-licensed.
          </p>
        </div>

        <div class="footer-col">
          <h3>Product</h3>
          <ul>
            <li><a href="/">Overview</a></li>
            <li><a href="/features/">Features &amp; Architecture</a></li>
            <li><a href="/pricing/">Pricing &amp; Beta</a></li>
            <li><a href="/faq/">Frequently Asked Questions</a></li>
          </ul>
        </div>

        <div class="footer-col">
          <h3>Workspace</h3>
          <ul>
            <li><a href="{sign_in}">Sign in</a></li>
            <li><a href="/beta/">Request Private Beta</a></li>
            <li><a href="/beta/#self-host">Self-Host with Docker</a></li>
            <li><a href="{github_url}" rel="noopener noreferrer">GitHub Repository</a></li>
          </ul>
        </div>

        <div class="footer-col">
          <h3>Legal &amp; Trust</h3>
          <ul>
            <li><a href="/privacy/">Privacy Policy</a></li>
            <li><a href="/terms/">Terms of Service</a></li>
            <li><a href="/beta/#feedback">Contact &amp; Feedback</a></li>
            <li><a href="/sitemap.xml">Sitemap</a></li>
          </ul>
        </div>
      </div>

      <div class="footer-bottom">
        <span>&copy; 2026 {copyright_holder} ({short}). Open-source core released under the {esc(b["license"])} License.</span>
        <span>Built for clarity — zero ads, zero recruiter resume-reselling, zero blind auto-applying.</span>
      </div>
    </div>
  </footer>

  <script src="/assets/site.js" defer></script>
</body>
</html>
"""


def build_home(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    sign_in = esc(app_url(cfg, "signInPath"))
    github_url = esc(cfg["urls"]["githubRepoUrl"])
    repo_dir = esc(repo_dirname(cfg))
    faqs = faq_entries(cfg)[:5]

    faq_html = "\n".join(
        f"""        <details class="faq-item">
          <summary>{esc(item["q"])}</summary>
          <div class="faq-answer"><p>{esc(item["a"])}</p></div>
        </details>"""
        for item in faqs
    )

    body = f"""    <section class="hero">
      <div class="container">
        <div class="hero-grid">
          <div>
            <div class="eyebrow">
              <span>Intelligent Job-Search Workspace</span>
              <span class="badge badge-beta">{esc(cfg["beta"]["statusLabel"])}</span>
            </div>
            <h1>{esc(b["tagline"])}</h1>
            <p class="lead">
              {name} replaces scattered tabs and brittle spreadsheets with one private command center.
              Discover listings across job boards and company career sites, score every role transparently
              on a 0–10 rubric using your own AI provider, draft tailored Word resumes and cover letters,
              research hiring contacts, and approve every application before it goes out.
            </p>
            <div class="hero-actions">
              <a class="btn btn-primary btn-lg" href="/beta/">Request Private Beta Access</a>
              <a class="btn btn-secondary btn-lg" href="#self-host">Self-Host Free (Docker)</a>
              <a class="btn btn-ghost btn-lg" href="{sign_in}">Sign in &rarr;</a>
            </div>
            <p class="hero-subnote">
              MIT-licensed self-hosted core available today. Hosted workspace is invite-only Private Beta (free during beta, BYO AI keys).
            </p>
          </div>

          <figure class="hero-frame">
            <div class="window-chrome" aria-hidden="true">
              <div class="window-dots"><span></span><span></span><span></span></div>
              <span>{short} Workspace — Pipeline Dashboard (Demo Tenant)</span>
            </div>
            <img src="/assets/dashboard.png" alt="{name} dashboard showing pipeline stages from New to Offer, score distribution, follow-up alerts, and recent jobs from the fictional demo tenant." width="1440" height="1000">
            <figcaption>Live app screenshot using fictional demo-tenant companies (Alex Morgan demo workspace).</figcaption>
          </figure>
        </div>

        <div class="trust-strip" aria-label="Verified platform highlights">
          <div class="trust-item">
            <strong>Bring Your Own AI</strong>
            <span>Anthropic, Gemini, OpenAI, or local Ollama — split Fast &amp; Strong tiers.</span>
          </div>
          <div class="trust-item">
            <strong>Multi-Pipeline Search</strong>
            <span>Primary search + up to 5 additional tracks with separate keywords &amp; lanes.</span>
          </div>
          <div class="trust-item">
            <strong>Real .docx Output</strong>
            <span>Tailored resumes (with your Word template) + 3 cover-letter variants.</span>
          </div>
          <div class="trust-item">
            <strong>Human Approval Gate</strong>
            <span>Nothing enters the Ready-to-Apply queue without verified files &amp; approval.</span>
          </div>
        </div>
      </div>
    </section>

    <section class="section section-alt" id="preview">
      <div class="container">
        <div class="section-header">
          <div class="eyebrow">Interactive Product Preview</div>
          <h2>Inspect the actual workflow before you deploy</h2>
          <p class="lead">
            Explore real demo-tenant views alongside an interactive 10-point scoring rubric and multi-pipeline
            tracker preview—matching the exact logic running in the codebase.
          </p>
        </div>

        <div class="tour-tabs" role="tablist" aria-label="Product workflow views">
          <button type="button" class="tour-tab" role="tab" id="tab-dashboard" aria-controls="panel-dashboard" aria-selected="true" tabindex="0">1. Dashboard &amp; Funnel</button>
          <button type="button" class="tour-tab" role="tab" id="tab-search" aria-controls="panel-search" aria-selected="false" tabindex="-1">2. Multi-Board Search</button>
          <button type="button" class="tour-tab" role="tab" id="tab-rubric" aria-controls="panel-rubric" aria-selected="false" tabindex="-1">3. 10-Point Fit Rubric</button>
          <button type="button" class="tour-tab" role="tab" id="tab-lanes" aria-controls="panel-lanes" aria-selected="false" tabindex="-1">4. Multi-Lane Ready Gate</button>
        </div>

        <div class="tour-panel" role="tabpanel" id="panel-dashboard" aria-labelledby="tab-dashboard">
          <div class="tour-panel-grid">
            <figure class="tour-screenshot">
              <img src="/assets/dashboard.png" alt="Dashboard view with New, Scored, Applied, Interview, and Offer stage counts, average fit score, and overdue follow-up alerts." width="1440" height="1000" loading="lazy">
              <figcaption>Dashboard screenshot from the fictional demo tenant (Light mode; Dark &amp; Match-device themes included).</figcaption>
            </figure>
            <div>
              <span class="badge badge-available">Available Now</span>
              <h3 style="margin-top:10px;">Your entire search pipeline at a glance</h3>
              <p class="lead" style="font-size:0.95rem;">
                Stop guessing where each application stands. The dashboard aggregates funnel stages, score
                bands, Ready-to-Apply counts, and overdue follow-up alerts in one view.
              </p>
              <ul class="check-list">
                <li><strong>Pause switch:</strong> One toggle pauses automated ingestion, parsing, and scoring without losing saved jobs.</li>
                <li><strong>14-day follow-up cadence:</strong> Configurable follow-up reminders surface overdue applications automatically.</li>
                <li><strong>Contextual Help drawer:</strong> Press <code>?</code> on any screen for plain-English guidance and optional ticket feedback.</li>
              </ul>
            </div>
          </div>
        </div>

        <div class="tour-panel" role="tabpanel" id="panel-search" aria-labelledby="tab-search" hidden>
          <div class="tour-panel-grid">
            <figure class="tour-screenshot">
              <img src="/assets/screenshot_search.png" alt="Search Job Boards screen with Indeed, LinkedIn, Google, Glassdoor, and ZipRecruiter checkboxes, company career site list, job type selector, and work arrangement filters." width="1440" height="1000" loading="lazy">
              <figcaption>Search Boards screenshot from the demo tenant. Supports Anthropic, Gemini, OpenAI, and Ollama for optional auto-scoring.</figcaption>
            </figure>
            <div>
              <span class="badge badge-available">Available Now</span>
              <h3 style="margin-top:10px;">Search boards &amp; direct company sites in parallel</h3>
              <p class="lead" style="font-size:0.95rem;">
                Query five major boards through JobSpy and pair them with direct company career pages—or bring
                in individual roles by URL, pasted JD, or Gmail LinkedIn job alert digests.
              </p>
              <ul class="check-list">
                <li><strong>Per-board live status:</strong> Manual searches run in the background with per-board progress and a Stop button that keeps already-imported jobs.</li>
                <li><strong>Job type &amp; work mode:</strong> Filter by All Types, Full Time, Contract, or Part Time, plus Remote only, Hybrid, or In-person.</li>
                <li><strong>Up to 5 additional pipelines:</strong> Run separate scheduled tracks (e.g., Leadership W-2 + Remote Contract) on one shared schedule with automatic deduplication.</li>
              </ul>
            </div>
          </div>
        </div>

        <div class="tour-panel" role="tabpanel" id="panel-rubric" aria-labelledby="tab-rubric" hidden>
          <div class="tour-panel-grid">
            <div id="rubric-sim" class="rubric-box">
              <h3 style="margin-bottom:14px;">Interactive 0–10 Scoring Rubric</h3>
              <div class="rubric-row">
                <div class="rubric-row-head"><label for="r-skills">Skills Match (Hard skill overlap with JD)</label><span id="r-skills-val">3 / 4</span></div>
                <input id="r-skills" type="range" min="0" max="4" value="3">
              </div>
              <div class="rubric-row">
                <div class="rubric-row-head"><label for="r-scope">Scope / Impact (Seniority &amp; leadership fit)</label><span id="r-scope-val">3 / 3</span></div>
                <input id="r-scope" type="range" min="0" max="3" value="3">
              </div>
              <div class="rubric-row">
                <div class="rubric-row-head"><label for="r-pay">Pay Alignment (Comp range vs. your targets)</label><span id="r-pay-val">2 / 2</span></div>
                <input id="r-pay" type="range" min="0" max="2" value="2">
              </div>
              <div class="rubric-row">
                <div class="rubric-row-head"><label for="r-gut">Gut Interest (Your manual signal)</label><span id="r-gut-val">1 / 1</span></div>
                <input id="r-gut" type="range" min="0" max="1" value="1">
              </div>
              <div class="rubric-result" aria-live="polite">
                <div>
                  <strong id="r-verdict" style="display:block;">Strong fit (8–10)</strong>
                  <span id="r-hint" style="font-size:0.84rem;color:var(--text-muted);">Stays in active tracking (default threshold 8), eligible for auto-doc generation &amp; company research.</span>
                </div>
                <div id="r-total" class="rubric-score-num score-high">9 / 10</div>
              </div>
            </div>
            <div>
              <span class="badge badge-available">Available Now</span>
              <h3 style="margin-top:10px;">Explainable fit scores—never a black box</h3>
              <p class="lead" style="font-size:0.95rem;">
                Every AI score breaks down why a role fits or misses: dimension rationales, keyword gaps,
                red flags, deal-breaker checks, and a recommended resume lane.
              </p>
              <ul class="check-list">
                <li><strong>Manual score override:</strong> Disagree with the model? Enter your own 0–10 score with a note—your override wins everywhere while the AI score stays on record in score history.</li>
                <li><strong>Automatic tidying:</strong> Low-scoring older postings archive nightly (default below 8 after 3 days) so your Tracker stays fast without deleting history.</li>
              </ul>
            </div>
          </div>
        </div>

        <div class="tour-panel" role="tabpanel" id="panel-lanes" aria-labelledby="tab-lanes" hidden>
          <div class="tour-panel-grid">
            <div class="rubric-box">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:10px;">
                <h3 style="margin:0;">Pipeline Dashboard &amp; Ready Gate (Example)</h3>
                <span style="font-size:0.78rem;color:var(--text-muted);">Illustrative fictional data</span>
              </div>
              <div class="pipeline-filter-bar" role="group" aria-label="Filter example jobs by search pipeline">
                <button type="button" class="pill-filter" data-pipeline-filter="all" aria-pressed="true">All Pipelines</button>
                <button type="button" class="pill-filter" data-pipeline-filter="primary" aria-pressed="false">Primary (Leadership W-2)</button>
                <button type="button" class="pill-filter" data-pipeline-filter="contract" aria-pressed="false">Remote Contract Track</button>
              </div>
              <div class="table-scroll">
                <table class="mock-table">
                  <thead>
                    <tr><th>Role</th><th>Pipeline</th><th>Resume Lane</th><th>Score</th><th>Posting</th><th>Ready?</th></tr>
                  </thead>
                  <tbody>
                    <tr data-pipeline-row="primary">
                      <td><strong>VP, Data Platform</strong><br><span style="color:var(--text-muted);font-size:0.8rem;">Northgate Robotics</span></td>
                      <td>Primary</td>
                      <td>Platform Leadership</td>
                      <td><strong class="score-high">9/10</strong></td>
                      <td><span class="badge badge-available">Open</span></td>
                      <td><span class="badge badge-available">Ready</span></td>
                    </tr>
                    <tr data-pipeline-row="contract">
                      <td><strong>ERP Migration Lead (6 mo)</strong><br><span style="color:var(--text-muted);font-size:0.8rem;">Halcyon Grid</span></td>
                      <td>Remote Contract</td>
                      <td>ERP Consulting</td>
                      <td><strong class="score-high">8/10</strong></td>
                      <td><span class="badge badge-available">Open</span></td>
                      <td><span class="badge badge-beta">Needs Approval</span></td>
                    </tr>
                    <tr data-pipeline-row="primary">
                      <td><strong>Director, Analytics</strong><br><span style="color:var(--text-muted);font-size:0.8rem;">Bluefin Analytics</span></td>
                      <td>Primary</td>
                      <td>Data Analytics</td>
                      <td><strong class="score-mid">7/10</strong></td>
                      <td><span class="badge badge-planned">Closed</span></td>
                      <td><span class="badge badge-planned">Held</span></td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
            <div>
              <span class="badge badge-available">Available Now</span>
              <h3 style="margin-top:10px;">Strict Ready-to-Apply criteria</h3>
              <p class="lead" style="font-size:0.95rem;">
                A role only enters your Ready-to-Apply queue (or exposes itself to optional JobPilot handoff)
                when every single check passes:
              </p>
              <ul class="check-list">
                <li><strong>Score &ge; 5/10</strong> (effective score, respecting manual overrides) and not skipped.</li>
                <li><strong>Explicit approval recorded</strong> with approval provenance &amp; timestamp.</li>
                <li><strong>Posting is not closed</strong> (checked nightly; closed postings drop out automatically).</li>
                <li><strong>Tailored .docx files exist on disk</strong> (both resume and cover letters verified non-empty).</li>
              </ul>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section class="section" id="features">
      <div class="container">
        <div class="section-header">
          <div class="eyebrow">Verified Capabilities</div>
          <h2>Everything you need to run a disciplined search</h2>
          <p class="lead">
            Every feature below is implemented in the repository today and tagged transparently by status.
            No vaporware, no inflated promises.
          </p>
        </div>

        <div class="grid-3">
          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">01</div>
              <span class="badge badge-available">Available</span>
            </div>
            <h3>Multi-Board &amp; Company Search</h3>
            <p>Search Indeed, LinkedIn, Google, Glassdoor, and ZipRecruiter via JobSpy, monitor direct company career sites, or import via URL, paste, or Gmail LinkedIn alert digests.</p>
          </article>

          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">02</div>
              <span class="badge badge-available">Available</span>
            </div>
            <h3>Multi-Lane Pipelines</h3>
            <p>Run a primary daily search plus up to 5 additional scheduled pipelines with independent keywords, job types, work modes, resume lanes, and Tracker dashboard filters.</p>
          </article>

          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">03</div>
              <span class="badge badge-available">Available</span>
            </div>
            <h3>Tailored Word (.docx) Packages</h3>
            <p>Generate tailored resumes using the built-in ATS layout or your own uploaded .docx template, plus 3 cover-letter variants (Direct, Consultative, Brief) guided by your writing samples.</p>
          </article>

          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">04</div>
              <span class="badge badge-available">Available</span>
            </div>
            <h3>Company &amp; Contact Research</h3>
            <p>Look up official company domains and relevant hiring leaders via web search—with optional BYO-key People Data Labs, Hunter, and Apollo lookups cached for 30 days.</p>
          </article>

          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">05</div>
              <span class="badge badge-available">Available</span>
            </div>
            <h3>Liveness, Follow-Ups &amp; Rejections</h3>
            <p>Nightly open/closed posting checks, configurable follow-up reminders, confirmation email parsing, and optional read-only Gmail IMAP scanning for rejection emails.</p>
          </article>

          <article class="card">
            <div class="card-top">
              <div class="card-icon" aria-hidden="true">06</div>
              <span class="badge badge-optional">Optional</span>
            </div>
            <h3>Private Network &amp; Agent API</h3>
            <p>Opt-in LinkedIn connections CSV directory (preview, deduplicate, export, or delete anytime) plus scoped management/executor API keys for optional JobPilot handoff.</p>
          </article>
        </div>

        <div style="margin-top:28px;text-align:center;">
          <a class="btn btn-secondary" href="/features/">Explore full feature &amp; provider breakdown &rarr;</a>
        </div>
      </div>
    </section>

    <section class="section section-alt" id="workflow">
      <div class="container">
        <div class="section-header">
          <div class="eyebrow">How It Works</div>
          <h2>Five deliberate steps from discovery to offer</h2>
          <p class="lead">
            Automate the repetitive collection and drafting work while keeping human judgment at every
            high-stakes decision point.
          </p>
        </div>

        <div class="steps-grid">
          <div class="step-card">
            <div class="step-num">1</div>
            <h3>Capture</h3>
            <p>Pull roles automatically on a daily schedule across boards and company career sites, or paste a URL/JD directly.</p>
          </div>
          <div class="step-card">
            <div class="step-num">2</div>
            <h3>Score &amp; Sort</h3>
            <p>Your Fast-tier AI scores every JD on the 0–10 rubric, flags deal-breakers, and recommends a resume lane you can override for any job.</p>
          </div>
          <div class="step-card">
            <div class="step-num">3</div>
            <h3>Research &amp; Draft</h3>
            <p>Your Strong-tier AI drafts a tailored .docx resume and three cover letters; company research surfaces hiring contacts.</p>
          </div>
          <div class="step-card">
            <div class="step-num">4</div>
            <h3>Review &amp; Approve</h3>
            <p>Inspect score rationales, tweak your lane or score override, download Word docs, and explicitly approve ready roles.</p>
          </div>
          <div class="step-card">
            <div class="step-num">5</div>
            <h3>Apply &amp; Follow Up</h3>
            <p>Apply directly (or hand off to JobPilot via scoped API), track outcomes, get 14-day reminders, and archive closed roles.</p>
          </div>
        </div>
      </div>
    </section>

    <section class="section" id="pricing">
      <div class="container">
        <div class="section-header section-header-center">
          <div class="eyebrow">Transparent Beta &amp; Pricing</div>
          <h2>Self-host free forever, or join the Private Beta</h2>
          <p class="lead">
            No hidden credit markups or surprise subscriptions. Run it on your own machine under the MIT
            license today, or request an invite to our hosted Private Beta.
          </p>
        </div>

        <div class="grid-3">
          <article class="pricing-card">
            <div class="card-top">
              <h3 style="margin:0;">Self-Hosted Open Source</h3>
              <span class="badge badge-available">Available</span>
            </div>
            <div class="price-figure">$0</div>
            <div class="price-sub">MIT License · Run with Docker Compose</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>Full workspace: multi-board search, pipelines, scoring, .docx docs, research &amp; Agent API</li>
              <li>Local JSON storage in <code>./data</code> with local auth &amp; optional OIDC SSO</li>
              <li>Bring your own AI keys (Anthropic, Gemini, OpenAI) or run local Ollama at $0 API cost</li>
            </ul>
            <a class="btn btn-secondary" href="#self-host">Deploy with Docker</a>
          </article>

          <article class="pricing-card pricing-card-featured">
            <div class="card-top">
              <h3 style="margin:0;">Hosted Private Beta</h3>
              <span class="badge badge-beta">Invite-Only</span>
            </div>
            <div class="price-figure">$0 <span style="font-size:0.95rem;font-weight:600;color:var(--text-muted);">during beta</span></div>
            <div class="price-sub">Managed instance · Per-user isolated workspace</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>No Docker or server upkeep — sign in via your one-time 7-day invite link</li>
              <li>Configure your own AI provider keys &amp; optional people-search keys inside Settings</li>
              <li>Direct feedback channel with screenshot redaction built into the Help drawer</li>
            </ul>
            <a class="btn btn-primary" href="/beta/">Request Beta Invite</a>
          </article>

          <article class="pricing-card">
            <div class="card-top">
              <h3 style="margin:0;">Managed Commercial</h3>
              <span class="badge badge-planned">Planned</span>
            </div>
            <div class="price-figure">TBD</div>
            <div class="price-sub">Pricing finalized before public GA</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>Self-service signup, transparent monthly tiers, and clear usage controls</li>
              <li>Automated backups, managed updates, and optional bundled AI quota</li>
              <li>Beta cohorts will receive advance notice before any billing begins</li>
            </ul>
            <a class="btn btn-secondary" href="/pricing/">Read Pricing &amp; Roadmap</a>
          </article>
        </div>
      </div>
    </section>

    <section class="section section-alt" id="self-host">
      <div class="container">
        <div class="grid-2" style="align-items:center;">
          <div>
            <div class="eyebrow">Self-Host in Minutes</div>
            <h2>Up and running locally with Docker Compose</h2>
            <p class="lead" style="font-size:0.98rem;">
              Want full control on your laptop or home server? Clone the repository, launch one container,
              and complete the first-login wizard in your browser.
            </p>
            <ul class="check-list">
              <li><strong>First-run setup:</strong> Open <code>http://localhost:8094/setup</code> to create your admin account (set <code>JSHQ_SETUP_TOKEN</code> for network-exposed hosts).</li>
              <li><strong>Portable data:</strong> All settings, jobs, and Word documents stay in <code>./data</code>.</li>
              <li><strong>Multi-user ready:</strong> Invite others via 7-day one-time links or connect OIDC SSO.</li>
            </ul>
            <div class="hero-actions" style="margin-top:20px;">
              <a class="btn btn-secondary" href="{github_url}" rel="noopener noreferrer">View on GitHub</a>
              <a class="btn btn-ghost" href="/beta/">Prefer hosted beta? &rarr;</a>
            </div>
          </div>

          <div class="card">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
              <strong style="font-size:0.9rem;">Quick Start (Docker Compose)</strong>
              <button type="button" id="copy-docker-btn" class="btn btn-secondary btn-sm">Copy</button>
            </div>
            <pre><code id="docker-quickstart-cmd">git clone {github_url}.git
cd {repo_dir}
docker compose up -d --build
# Open http://localhost:8094/setup</code></pre>
            <p style="font-size:0.82rem;margin-top:12px;">
              Stack: FastAPI (Python 3.11) · Vanilla HTML/JS/CSS · python-docx · APScheduler · JSON storage.
            </p>
          </div>
        </div>
      </div>
    </section>

    <section class="section" id="faq">
      <div class="container container-narrow">
        <div class="section-header section-header-center">
          <div class="eyebrow">Common Questions</div>
          <h2>Straight answers before you start</h2>
        </div>

        <div class="faq-list">
{faq_html}
        </div>

        <div style="text-align:center;margin-top:24px;">
          <a class="btn btn-secondary" href="/faq/">Read all frequently asked questions &rarr;</a>
        </div>
      </div>
    </section>

    <section class="section section-compact">
      <div class="container">
        <div class="callout">
          <div style="max-width:640px;">
            <h2 style="margin-bottom:8px;">Ready to bring order to your job search?</h2>
            <p class="lead" style="font-size:0.98rem;">
              Join the invite-only Private Beta, self-host the MIT release today, or sign in to your existing workspace.
            </p>
          </div>
          <div style="display:flex;flex-wrap:wrap;gap:10px;">
            <a class="btn btn-primary btn-lg" href="/beta/">Request Beta Access</a>
            <a class="btn btn-secondary btn-lg" href="{sign_in}">Sign in</a>
          </div>
        </div>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/",
        title=f"{b['name']} — Intelligent Job-Search Workspace & Application Pipeline",
        description=b["description"],
        body_html=body,
        jsonld_items=[software_jsonld(cfg), faq_jsonld(faqs)],
    )


def build_features(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    api_docs = esc(app_url(cfg, "apiDocsPath"))

    body = f"""    <section class="page-banner">
      <div class="container">
        <div class="eyebrow">Product Capabilities &amp; Architecture</div>
        <h1>Every capability in {name}, honestly labeled</h1>
        <p class="lead" style="max-width:740px;">
          A complete breakdown of what is available in the codebase today, what is opt-in, and what is
          planned on the commercial roadmap.
        </p>
      </div>
    </section>

    <section class="section">
      <div class="container">
        <div class="section-header">
          <h2>Feature Status Matrix</h2>
          <p class="lead">Verified directly against the application source code.</p>
        </div>

        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>Capability</th><th>Status</th><th>Verified Details</th></tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>Multi-Board &amp; Company Site Discovery</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Queries Indeed, LinkedIn, Google, Glassdoor, and ZipRecruiter via JobSpy plus user-configured company career sites. Background execution with per-board status and graceful stop.</td>
              </tr>
              <tr>
                <td><strong>Multi-Lane Scheduled Pipelines</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Primary daily board search plus up to 5 Additional Job Pipelines, each with independent keywords (up to 10 lines), job type (All/Full Time/Contract/Part Time), work arrangement (Remote/Hybrid/In-person), resume lane, and Tracker dashboard filter.</td>
              </tr>
              <tr>
                <td><strong>Transparent 0–10 Fit Scoring</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Skills Match (0–4), Scope/Impact (0–3), Pay Alignment (0–2), Gut Interest (0–1), keyword gaps, red flags, deal-breaker cuts, manual score overrides, and full score history.</td>
              </tr>
              <tr>
                <td><strong>Tailored .docx Resumes &amp; Cover Letters</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Upload up to three distinct resumes with custom labels and descriptions. Use the built-in ATS template or upload your own .docx template. Add writing samples to guide the tone and choose from three cover letter styles (Direct, Consultative, Brief).</td>
              </tr>
              <tr>
                <td><strong>Company &amp; People Research</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Web search for official company domains and relevant contacts (Claude web search or optional SearXNG + local model), plus optional per-account People Data Labs, Hunter, and Apollo integrations with 30-day caching.</td>
              </tr>
              <tr>
                <td><strong>Posting Liveness &amp; Auto-Archive</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Nightly checks mark closed postings so they drop out of Ready to Apply. Older low-scoring jobs archive automatically (never deleting data and never archiving Applied, Interview, or Offer roles).</td>
              </tr>
              <tr>
                <td><strong>Follow-Ups &amp; Gmail Integration</strong></td>
                <td><span class="badge badge-optional">Optional</span></td>
                <td>Configurable follow-up reminders (default 14 days), confirmation email parsing (including interview-request detection on pasted emails), optional SMTP sending, LinkedIn Job Alerts IMAP intake, and read-only nightly Gmail rejection scanning.</td>
              </tr>
              <tr>
                <td><strong>Private LinkedIn Network Directory</strong></td>
                <td><span class="badge badge-optional">Optional</span></td>
                <td>Off by default. Import your own LinkedIn connections CSV (up to 10 MB) with preview-before-commit, search by employer, resolve duplicates, and export or delete all network data anytime.</td>
              </tr>
              <tr>
                <td><strong>Scoped Agent API &amp; JobPilot Handoff</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td><code>X-API-Key</code> authentication with separate management and rotatable executor keys, strict Ready-to-Apply checks, idempotent application-result reporting, and scope-denied audit logging.</td>
              </tr>
              <tr>
                <td><strong>Accounts, Invites &amp; OIDC SSO</strong></td>
                <td><span class="badge badge-available">Available</span></td>
                <td>Per-user isolated storage, scrypt password auth, HTTP-only HMAC cookies, admin-created 7-day one-time invite links (<code>/accept-invite</code>), first-login setup wizard, and optional OIDC SSO.</td>
              </tr>
              <tr>
                <td><strong>In-App Help &amp; Feedback Drawer</strong></td>
                <td><span class="badge badge-optional">Optional</span></td>
                <td>Built-in page-aware Help drawer (<code>?</code>). When connected to a ticket backend, users can send help/bug/idea messages with an optional screenshot redaction canvas.</td>
              </tr>
              <tr>
                <td><strong>Self-Service Signup &amp; Commercial Billing</strong></td>
                <td><span class="badge badge-planned">Planned</span></td>
                <td>Not yet enabled. Hosted access currently uses invite-only Private Beta; self-service registration and paid tiers are planned prior to commercial GA.</td>
              </tr>
              <tr>
                <td><strong>Automated Inbox Interview-Status Promotion</strong></td>
                <td><span class="badge badge-planned">Planned</span></td>
                <td>Today, pasted confirmation emails detect interview requests and the nightly Gmail scan reports interview-sounding mail in its summary without auto-mutating job status.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="section section-alt">
      <div class="container">
        <div class="section-header">
          <h2>Multi-Provider AI Routing</h2>
          <p class="lead">
            Configure your <strong>Fast</strong> tier (scoring, metadata, research) and <strong>Strong</strong> tier
            (resumes, cover letters, outreach messages) independently in <strong>Settings &rarr; AI</strong>.
          </p>
        </div>

        <div class="grid-2">
          <div class="card">
            <h3>Cloud Providers (BYO API Key)</h3>
            <ul class="check-list">
              <li><strong>Anthropic (Claude):</strong> Supported for Fast and Strong tiers plus web-search company research.</li>
              <li><strong>Google Gemini:</strong> Supported for Fast and Strong tiers with built-in truncation detection.</li>
              <li><strong>OpenAI &amp; Compatible Servers:</strong> Works with OpenAI API keys or a custom OpenAI-compatible base URL.</li>
            </ul>
          </div>
          <div class="card">
            <h3>Local &amp; Self-Hosted Inference</h3>
            <ul class="check-list">
              <li><strong>Ollama:</strong> Connect a local or LAN Ollama server for zero-API-cost scoring and drafting.</li>
              <li><strong>Batch Ollama Split:</strong> Optional separate batch Ollama URL so large nightly scoring or backfill runs never slow down interactive use.</li>
              <li><strong>Connection Tests:</strong> Built-in per-provider health checks before you run a pipeline.</li>
            </ul>
          </div>
        </div>
      </div>
    </section>

    <section class="section">
      <div class="container">
        <div class="grid-2" style="align-items:start;">
          <div class="card">
            <div class="card-top">
              <h3 style="margin:0;">Scoped Agent API &amp; OpenAPI Reference</h3>
              <span class="badge badge-available">Available</span>
            </div>
            <p style="margin-bottom:12px;">
              {short} exposes browser session routes for the web app and <code>X-API-Key</code> routes for
              automation agents such as JobPilot. Management keys control review and intake; rotatable executor
              keys can only read the ready queue, download verified .docx files, and submit outcomes or evidence.
            </p>
            <p style="font-size:0.86rem;">
              Running your own instance? Interactive Swagger documentation is generated automatically at
              <a href="{api_docs}"><code>{api_docs}</code></a> (FastAPI OpenAPI).
            </p>
          </div>
          <div class="card">
            <div class="card-top">
              <h3 style="margin:0;">Security &amp; Data Isolation</h3>
              <span class="badge badge-available">Available</span>
            </div>
            <p>
              Each user's jobs, resumes, templates, API keys, and optional network contacts live in an isolated
              per-user storage directory. Network-accessible initial deployments can require a server-side
              <code>JSHQ_SETUP_TOKEN</code> before creating the first admin account.
            </p>
          </div>
        </div>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/features/",
        title=f"Features & Architecture — {b['name']}",
        description=f"Explore every verified feature of {b['name']}: multi-pipeline search, 0–10 scoring rubric, tailored Word documents, multi-provider AI routing, company research, and scoped Agent API.",
        body_html=body,
        jsonld_items=[software_jsonld(cfg)],
    )


def build_pricing(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])

    body = f"""    <section class="page-banner">
      <div class="container">
        <div class="eyebrow">Pricing &amp; Beta Transparency</div>
        <h1>Honest access options—no hidden markups</h1>
        <p class="lead" style="max-width:740px;">
          {name} is available today as an MIT-licensed self-hosted application and as a free, invite-only
          Hosted Private Beta. Commercial subscription tiers are not yet billed and will be published with
          advance notice before general availability.
        </p>
      </div>
    </section>

    <section class="section">
      <div class="container">
        <div class="grid-3">
          <article class="pricing-card">
            <div class="card-top">
              <h3 style="margin:0;">Self-Hosted (MIT)</h3>
              <span class="badge badge-available">Available Now</span>
            </div>
            <div class="price-figure">$0</div>
            <div class="price-sub">Forever free under the MIT License</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>Run locally or on your own server via Docker Compose</li>
              <li>Unlimited pipelines (up to 5 additional tracks per account), jobs, and .docx exports</li>
              <li>Multi-user local accounts, 7-day invite links, and optional OIDC SSO</li>
              <li>Bring your own AI keys or run Ollama locally</li>
            </ul>
            <a class="btn btn-secondary" href="/beta/#self-host">Self-Host Quick Start</a>
          </article>

          <article class="pricing-card pricing-card-featured">
            <div class="card-top">
              <h3 style="margin:0;">Hosted Private Beta</h3>
              <span class="badge badge-beta">Current Cohort</span>
            </div>
            <div class="price-figure">$0 <span style="font-size:0.95rem;font-weight:600;color:var(--text-muted);">during beta</span></div>
            <div class="price-sub">Invite-only managed hosting · No card required</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>Zero server setup — onboard with a one-time invite link</li>
              <li>Per-user isolated workspace with the first-login setup wizard</li>
              <li>Connect your own Anthropic, Gemini, OpenAI, or people-search keys</li>
              <li>Shape the roadmap directly via in-app feedback &amp; beta check-ins</li>
            </ul>
            <a class="btn btn-primary" href="/beta/">Request Beta Access</a>
          </article>

          <article class="pricing-card">
            <div class="card-top">
              <h3 style="margin:0;">Managed Commercial</h3>
              <span class="badge badge-planned">Planned (Pre-GA)</span>
            </div>
            <div class="price-figure">TBD</div>
            <div class="price-sub">Pricing to be announced prior to GA</div>
            <ul class="check-list" style="margin-bottom:24px;">
              <li>Self-service account registration and billing portal</li>
              <li>Managed hosting, backups, and predictable plan tiers</li>
              <li>Export your full workspace data anytime — zero lock-in</li>
              <li>No surprise charges: beta users opt in explicitly before any paid plan starts</li>
            </ul>
            <a class="btn btn-secondary" href="/beta/">Join Beta Waitlist</a>
          </article>
        </div>
      </div>
    </section>

    <section class="section section-alt">
      <div class="container container-narrow">
        <h2>Understanding Third-Party API Costs (BYO Keys)</h2>
        <p class="lead" style="font-size:0.98rem;margin-bottom:20px;">
          Because {short} connects directly to the AI and contact-lookup services you choose, you keep full
          visibility and control over external usage costs:
        </p>
        <div class="table-scroll">
          <table class="data-table">
            <thead>
              <tr><th>Service Type</th><th>Required?</th><th>Cost Control Built Into {short}</th></tr>
            </thead>
            <tbody>
              <tr>
                <td><strong>AI Providers</strong> (Anthropic, Gemini, OpenAI, Ollama)</td>
                <td>One provider needed for AI scoring &amp; drafting</td>
                <td>Split Fast vs. Strong tiers (e.g., low-cost or local model for bulk scoring, stronger model only for final resumes). Auto-score and auto-generate are opt-in with score thresholds.</td>
              </tr>
              <tr>
                <td><strong>People Search</strong> (PDL, Hunter, Apollo)</td>
                <td>Optional (off by default)</td>
                <td>Per-account keys only; 30-day per-company cache; "stop at first match" mode; auto-research does not spend credits unless explicitly enabled.</td>
              </tr>
              <tr>
                <td><strong>Job Board Search</strong> (JobSpy &amp; Company Sites)</td>
                <td>Built-in</td>
                <td>Runs directly from the workspace with configurable results-per-board and hours-old limits.</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/pricing/",
        title=f"Pricing & Private Beta — {b['name']}",
        description=f"Transparent access and pricing for {b['name']}: free MIT-licensed self-hosting, free invite-only Hosted Private Beta, and planned commercial tiers.",
        body_html=body,
        jsonld_items=[software_jsonld(cfg)],
    )


def build_faq(cfg: dict) -> str:
    b = cfg["brand"]
    entries = faq_entries(cfg)
    faq_html = "\n".join(
        f"""        <details class="faq-item">
          <summary>{esc(item["q"])}</summary>
          <div class="faq-answer"><p>{esc(item["a"])}</p></div>
        </details>"""
        for item in entries
    )

    body = f"""    <section class="page-banner">
      <div class="container container-narrow">
        <div class="eyebrow">Frequently Asked Questions</div>
        <h1>How {esc(b["name"])} works in practice</h1>
        <p class="lead">
          Direct, technical answers about AI providers, privacy, approval gates, multi-pipeline search,
          and deployment options.
        </p>
      </div>
    </section>

    <section class="section">
      <div class="container container-narrow">
        <div class="faq-list">
{faq_html}
        </div>

        <div class="callout" style="margin-top:36px;">
          <div>
            <h2 style="font-size:1.35rem;margin-bottom:6px;">Still have a question?</h2>
            <p class="lead" style="font-size:0.95rem;">Reach out through our beta &amp; feedback page or open an issue on GitHub.</p>
          </div>
          <a class="btn btn-primary" href="/beta/#feedback">Contact &amp; Feedback</a>
        </div>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/faq/",
        title=f"FAQ — {b['name']}",
        description=f"Answers to common questions about {b['name']}: AI providers, privacy, JobSpy boards, multi-lane resumes, Gmail integration, JobPilot API, and pricing.",
        body_html=body,
        jsonld_items=[faq_jsonld(entries)],
    )


def build_beta(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    sign_in = esc(app_url(cfg, "signInPath"))
    setup_url = esc(app_url(cfg, "setupPath"))
    accept_invite = esc(app_url(cfg, "acceptInvitePath"))
    github_url = esc(cfg["urls"]["githubRepoUrl"])
    repo_dir = esc(repo_dirname(cfg))
    issues_url = esc(cfg["urls"]["issuesUrl"])
    beta_email = esc(cfg["contact"]["betaEmail"])
    endpoint = esc(cfg["contact"].get("betaFormEndpoint") or "")

    body = f"""    <section class="page-banner">
      <div class="container">
        <div class="eyebrow">Onboarding &amp; Contact</div>
        <h1>Get started with {name}</h1>
        <p class="lead" style="max-width:740px;">
          Sign in to an existing workspace, accept an admin invite, request Hosted Private Beta access, or
          deploy the MIT-licensed self-hosted edition with Docker Compose.
        </p>
      </div>
    </section>

    <section class="section">
      <div class="container">
        <div class="grid-3" style="margin-bottom:44px;">
          <article class="card">
            <div class="card-top">
              <h3 style="margin:0;">Existing User</h3>
              <span class="badge badge-available">Live Route</span>
            </div>
            <p style="margin-bottom:16px;">Already have an account on this workspace? Sign in at <code>{sign_in}</code> with your email/password or configured OIDC SSO.</p>
            <a class="btn btn-primary" style="margin-top:auto;" href="{sign_in}">Sign in to workspace</a>
          </article>

          <article class="card">
            <div class="card-top">
              <h3 style="margin:0;">Have an Invite Link?</h3>
              <span class="badge badge-beta">7-Day One-Time</span>
            </div>
            <p style="margin-bottom:16px;">Admin invites open on <code>{accept_invite}?token=...</code> where you set your own name and password, then launch the first-login setup wizard.</p>
            <span style="margin-top:auto;font-size:0.84rem;color:var(--text-muted);">Open the exact link sent by your workspace admin.</span>
          </article>

          <article class="card">
            <div class="card-top">
              <h3 style="margin:0;">Self-Hosting Locally?</h3>
              <span class="badge badge-available">Docker</span>
            </div>
            <p style="margin-bottom:16px;">Fresh self-hosted deployments create their first admin account at <code>{setup_url}</code> (protected by <code>JSHQ_SETUP_TOKEN</code> if set).</p>
            <a class="btn btn-secondary" style="margin-top:auto;" href="#self-host">View Docker Quick Start</a>
          </article>
        </div>

        <div class="grid-2" id="feedback" style="align-items:start;">
          <div class="form-card">
            <div class="eyebrow">Hosted Private Beta &amp; Feedback</div>
            <h2 style="font-size:1.55rem;">Request beta access or send feedback</h2>
            <p class="lead" style="font-size:0.93rem;margin-bottom:20px;">
              Hosted workspaces are onboarded in small invite-only cohorts. Submit your details below to
              request an invite or share product feedback.
            </p>
            <form id="beta-request-form" data-brand="{name}" data-endpoint="{endpoint}" data-mailto="{beta_email}" novalidate>
              <div class="field">
                <label for="bf-name">Your name</label>
                <input type="text" id="bf-name" name="name" autocomplete="name" required aria-required="true" placeholder="Alex Morgan">
              </div>
              <div class="field">
                <label for="bf-email">Email address</label>
                <input type="email" id="bf-email" name="email" autocomplete="email" required aria-required="true" placeholder="you@example.com">
              </div>
              <div class="field">
                <label for="bf-interest">What are you reaching out about?</label>
                <select id="bf-interest" name="interest">
                  <option value="Hosted Private Beta">Request Hosted Private Beta invite</option>
                  <option value="Self-Hosting Question">Self-hosting / Docker setup question</option>
                  <option value="Product Feedback">Product feedback or feature idea</option>
                  <option value="Partnership / Commercial">Commercial or team inquiry</option>
                </select>
              </div>
              <div class="field">
                <label for="bf-focus">Target roles or search tracks (optional)</label>
                <input type="text" id="bf-focus" name="searchFocus" placeholder="e.g., Director of Engineering W-2 + Remote Contract">
              </div>
              <div class="field">
                <label for="bf-ai">Preferred AI provider (optional)</label>
                <select id="bf-ai" name="aiProvider">
                  <option value="Undecided">Not decided yet</option>
                  <option value="Anthropic (Claude)">Anthropic (Claude)</option>
                  <option value="Google Gemini">Google Gemini</option>
                  <option value="OpenAI / Compatible">OpenAI or compatible endpoint</option>
                  <option value="Local Ollama">Local Ollama</option>
                </select>
              </div>
              <div class="field">
                <label for="bf-notes">Message / workflow notes (optional)</label>
                <textarea id="bf-notes" name="notes" placeholder="Tell us what you want to streamline in your job search..."></textarea>
              </div>
              <div style="display:flex;flex-wrap:wrap;gap:10px;">
                <button type="submit" class="btn btn-primary">Send Request</button>
                <button type="button" id="copy-beta-request" class="btn btn-secondary">Copy Summary</button>
              </div>
              <div id="beta-form-status" class="form-status" role="status" aria-live="polite"></div>
              <p class="field-hint">
                You can also email <a href="mailto:{beta_email}">{beta_email}</a> directly or open a public issue on
                <a href="{issues_url}" rel="noopener noreferrer">GitHub Issues</a>.
              </p>
            </form>
          </div>

          <div style="display:flex;flex-direction:column;gap:20px;">
            <div class="card" id="self-host">
              <h3>Self-Host Quick Start</h3>
              <p style="margin-bottom:12px;">Requires Docker with the Compose plugin.</p>
              <pre><code>git clone {github_url}.git
cd {repo_dir}
docker compose up -d --build
# Create first admin at http://localhost:8094/setup</code></pre>
              <p style="font-size:0.86rem;margin-top:12px;">
                For network-accessible deployments, set <code>JSHQ_SETUP_TOKEN</code> in your container
                environment before exposing port <code>8094</code>.
              </p>
            </div>

            <div class="card">
              <h3>In-App Feedback for Signed-In Users</h3>
              <p>
                Signed-in users on instances configured with a ticket backend can press <code>?</code> to open
                the Help drawer and submit <strong>I need more help</strong>, <strong>Something isn't right</strong>,
                or <strong>I have an idea</strong>—including an optional screenshot editor that lets you black out
                private information before sending.
              </p>
            </div>
          </div>
        </div>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/beta/",
        title=f"Beta Access, Onboarding & Contact — {b['name']}",
        description=f"Request Hosted Private Beta access to {b['name']}, sign in to your workspace, self-host with Docker Compose, or send feedback.",
        body_html=body,
    )


def build_privacy(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    privacy_email = esc(cfg["contact"]["privacyEmail"])

    body = f"""    <section class="page-banner">
      <div class="container container-narrow">
        <div class="eyebrow">Legal &amp; Privacy</div>
        <h1>Privacy Policy</h1>
        <p class="lead">Plain-English summary of how {name} handles your data across self-hosted and hosted beta deployments.</p>
      </div>
    </section>

    <section class="section">
      <div class="container container-narrow prose">
        <div class="meta-note">
          <strong>Effective Date:</strong> December 10, 2026 &nbsp;|&nbsp; <strong>Applies to:</strong> {name} ({short}) public marketing website and Hosted Private Beta workspace.
        </div>

        <h2>1. Two Deployment Models</h2>
        <ul>
          <li><strong>Self-Hosted Edition (MIT License):</strong> When you run {short} on your own machine or server, we do not receive, view, or collect your job listings, resumes, profile fields, API keys, or analytics. All workspace data remains in your own <code>./data</code> directory.</li>
          <li><strong>Hosted Private Beta &amp; Public Marketing Site:</strong> This policy explains what is processed when you visit our public site, request beta access, or use an invite-only hosted workspace operated by us.</li>
        </ul>

        <h2>2. Data Stored in a Hosted Workspace</h2>
        <p>When you accept an invite to a hosted beta workspace, your account stores only what you provide or import inside an isolated per-user storage directory:</p>
        <ul>
          <li><strong>Account credentials:</strong> Name, email address, and scrypt-hashed password (or OIDC subject claim if SSO is used), plus an HTTP-only HMAC-signed session cookie for authentication.</li>
          <li><strong>Career &amp; job data:</strong> Profile details, compensation targets, uploaded resumes and templates, optional writing samples, saved jobs, fit scores, generated Word documents, notes, and follow-up dates.</li>
          <li><strong>User-supplied integration keys:</strong> API keys you choose to enter in Settings (AI providers, optional People Data Labs / Hunter / Apollo, optional Gmail app password). Keys are scoped strictly to your own account.</li>
        </ul>

        <h2>3. Third-Party Providers You Choose to Connect</h2>
        <p>{short} is bring-your-own-provider by design. Data leaves the workspace only when you trigger or enable a specific integration:</p>
        <ul>
          <li><strong>AI Providers (Anthropic, Google Gemini, OpenAI, or Ollama):</strong> When scoring jobs or drafting resumes, cover letters, or outreach notes, the relevant job description, profile details, and resume/writing-sample text are sent to the provider you configured. Review your chosen provider's privacy terms (for example, free-tier API plans may have different training policies than paid API tiers).</li>
          <li><strong>Optional People Search (PDL, Hunter, Apollo):</strong> Only queried when you click <em>Research Company</em> (or explicitly opt into credit usage during auto-research), sending company/role search terms using your own key.</li>
          <li><strong>Optional Gmail Integration:</strong> If enabled, IMAP reads are read-only (message flags are never altered) for LinkedIn Job Alerts intake and deterministic rejection matching on applied jobs.</li>
          <li><strong>Optional Network Directory:</strong> Off by default. If enabled and you import a LinkedIn connections CSV, you can preview changes before saving, export your data, or permanently delete all imported contacts at any time.</li>
        </ul>

        <h2>4. In-App Feedback &amp; Screenshots</h2>
        <p>If in-app feedback is enabled on a hosted workspace and you submit a help, bug, or idea ticket, {short} forwards your message, current page name, viewport/browser info, and recent non-sensitive error summaries (never passwords or resumes) to the support ticket backend. Screenshots are optional, include a built-in black-box redaction tool, require explicit consent, and are not stored inside {short}.</p>

        <h2>5. Marketing Website Tracking &amp; Cookies</h2>
        <p>This public marketing website does not run advertising trackers, cross-site retargeting pixels, or third-party ad networks. Theme preference (light/dark) is stored locally in your browser's <code>localStorage</code>. Privacy-first, cookieless analytics may be enabled via configuration without collecting personal identifiers.</p>

        <h2>6. Data Retention, Export &amp; Deletion</h2>
        <p>You can export your configuration and delete optional Network data directly from the application. Hosted Private Beta users can request a full export or deletion of their workspace data at any time by contacting <a href="mailto:{privacy_email}">{privacy_email}</a>.</p>

        <h2>7. Contact</h2>
        <p>Questions or privacy requests? Email <a href="mailto:{privacy_email}">{privacy_email}</a>.</p>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/privacy/",
        title=f"Privacy Policy — {b['name']}",
        description=f"Privacy Policy for {b['name']}: self-hosted local storage, Hosted Private Beta data isolation, BYO AI provider transfers, optional Gmail/Network handling, and zero ad trackers.",
        body_html=body,
    )


def build_terms(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    short = esc(b["shortName"])
    support_email = esc(cfg["contact"]["supportEmail"])
    github_url = esc(cfg["urls"]["githubRepoUrl"])

    body = f"""    <section class="page-banner">
      <div class="container container-narrow">
        <div class="eyebrow">Legal</div>
        <h1>Terms of Service</h1>
        <p class="lead">Clear terms covering the MIT-licensed self-hosted software and the invite-only Hosted Private Beta.</p>
      </div>
    </section>

    <section class="section">
      <div class="container container-narrow prose">
        <div class="meta-note">
          <strong>Effective Date:</strong> December 10, 2026 &nbsp;|&nbsp; <strong>Applies to:</strong> {name} ({short}) public website and Hosted Private Beta service.
        </div>

        <h2>1. Open-Source Software vs. Hosted Service</h2>
        <p>The {name} source code published at <a href="{github_url}" rel="noopener noreferrer">{github_url}</a> is licensed under the <strong>MIT License</strong>. Self-hosted usage is governed by the MIT License included in the repository. These Terms govern access to this public website and any Hosted Private Beta workspace operated by us.</p>

        <h2>2. Private Beta Service</h2>
        <p>Hosted workspaces are currently provided on an invite-only <strong>Private Beta</strong> basis at no software fee while commercial plans are finalized. Features may evolve, and beta availability is provided "as is" without formal SLA guarantees. We will provide advance notice before introducing any paid subscription requirements—no user will be charged automatically without explicit opt-in.</p>

        <h2>3. Your Responsibilities &amp; Acceptable Use</h2>
        <ul>
          <li><strong>Review AI-generated materials:</strong> Tailored resumes, cover letters, outreach drafts, and fit scores are generated by your selected AI provider. You are solely responsible for verifying accuracy and truthfulness before submitting any job application.</li>
          <li><strong>Respect third-party terms:</strong> When searching job boards, company career sites, or using third-party AI, email, or people-search APIs with your keys, you agree to comply with those providers' terms of service and applicable laws.</li>
          <li><strong>Account security:</strong> Keep your password, session, API keys, and invite links confidential. Do not attempt to access another user's workspace or bypass API key scopes.</li>
        </ul>

        <h2>4. Bring-Your-Own API Keys &amp; Third-Party Charges</h2>
        <p>Any usage charges incurred from third-party AI providers (such as Anthropic, Google Gemini, or OpenAI) or people-search providers (such as People Data Labs, Hunter, or Apollo) using keys you enter in Settings are billed directly by those providers under your agreements with them.</p>

        <h2>5. Your Content &amp; Ownership</h2>
        <p>You retain full ownership of all resumes, writing samples, job notes, generated documents, and contact data you upload or create in {short}. We claim no ownership over your career materials and do not sell your resume or profile to recruiters or third parties.</p>

        <h2>6. Termination &amp; Data Export</h2>
        <p>You may stop using the hosted beta or request account deletion at any time. We reserve the right to suspend accounts that abuse hosted infrastructure or violate acceptable use. Outside of security emergencies, we will provide reasonable notice and opportunity to export your data before discontinuing a hosted beta workspace.</p>

        <h2>7. Limitation of Liability</h2>
        <p>To the maximum extent permitted by law, {name} and its contributors are not liable for indirect, incidental, or consequential damages, hiring outcomes, missed postings, or third-party API outages arising from use of the software or beta service.</p>

        <h2>8. Contact</h2>
        <p>Questions about these terms? Email <a href="mailto:{support_email}">{support_email}</a>.</p>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/terms/",
        title=f"Terms of Service — {b['name']}",
        description=f"Terms of Service for {b['name']}: MIT self-hosted license, Hosted Private Beta terms, user responsibility for AI-assisted applications, and data ownership.",
        body_html=body,
    )


def build_404(cfg: dict) -> str:
    b = cfg["brand"]
    name = esc(b["name"])
    domain = esc(b["domain"])
    sign_in = esc(app_url(cfg, "signInPath"))
    support_email = esc(cfg["contact"]["supportEmail"])

    body = f"""    <section class="error-page">
      <div class="container">
        <div class="error-hero">
          <div class="error-code" aria-label="HTTP status 404">404 &middot; Page Not Found</div>
          <h1>This page isn&rsquo;t in your pipeline</h1>
          <p class="lead">
            The link you followed on {name} may have moved, expired, or been typed incorrectly.
            Jump back into the main site below or sign in to your workspace.
          </p>
          <div class="error-actions">
            <a class="btn btn-primary btn-lg" href="/">Return to Overview</a>
            <a class="btn btn-secondary btn-lg" href="/beta/">Request Beta Access</a>
            <a class="btn btn-ghost btn-lg" href="{sign_in}">Sign in &rarr;</a>
          </div>
        </div>

        <nav class="error-links-grid" aria-label="Helpful destinations">
          <a class="error-link-card" href="/">
            <strong>Overview &rarr;</strong>
            <span>See how {name} turns scattered job boards into a scored, ready-to-apply pipeline.</span>
          </a>
          <a class="error-link-card" href="/features/">
            <strong>Features &amp; Architecture &rarr;</strong>
            <span>Inspect the verified capability matrix, multi-provider AI routing, and scoped Agent API.</span>
          </a>
          <a class="error-link-card" href="/beta/">
            <strong>Beta Access &amp; Self-Hosting &rarr;</strong>
            <span>Request an invite to Hosted Private Beta, accept an invite link, or deploy with Docker Compose.</span>
          </a>
          <a class="error-link-card" href="/faq/">
            <strong>Frequently Asked Questions &rarr;</strong>
            <span>Straight technical answers on privacy, BYO AI keys, multi-lane resumes, and approval gates.</span>
          </a>
        </nav>

        <p class="error-support-note">
          Still stuck on <code>{domain}</code>? Email <a href="mailto:{support_email}">{support_email}</a> and let us know which link brought you here.
        </p>
      </div>
    </section>"""

    return render_layout(
        cfg,
        route="/404.html",
        title=f"Page Not Found (404) — {b['name']}",
        description=f"The requested page on {b['name']} could not be found. Return to the overview, features, beta access, or FAQ page.",
        body_html=body,
        robots="noindex",
        include_canonical=False,
    )


def build_sitemap(cfg: dict, routes: list[tuple[str, str, str]]) -> str:
    today = dt.date.today().isoformat()
    entries = []
    for route, freq, priority in routes:
        loc = esc(canonical_for(cfg, route))
        entries.append(
            f"  <url>\n"
            f"    <loc>{loc}</loc>\n"
            f"    <lastmod>{today}</lastmod>\n"
            f"    <changefreq>{freq}</changefreq>\n"
            f"    <priority>{priority}</priority>\n"
            f"  </url>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )


def build_robots(cfg: dict) -> str:
    sitemap = canonical_for(cfg, "/sitemap.xml")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /auth/\n"
        "Disallow: /setup\n"
        "Disallow: /accept-invite\n"
        f"\nSitemap: {sitemap}\n"
    )


def write_page(rel_path: str, content: str) -> None:
    target = DIST_DIR / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def main() -> None:
    cfg = load_config()
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    assets_dir = DIST_DIR / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Copy static source assets
    for name in ("styles.css", "site.js", "favicon.svg"):
        shutil.copy2(SRC_DIR / name, assets_dir / name)

    # Copy verified clean product screenshots from docs/ (brand-neutral favicon.svg is used for marks)
    for src_path, dest_name in (
        (REPO_ROOT / "docs" / "dashboard.png", "dashboard.png"),
        (REPO_ROOT / "docs" / "screenshot_search.png", "screenshot_search.png"),
    ):
        if src_path.is_file():
            shutil.copy2(src_path, assets_dir / dest_name)

    # Render branded OG card SVG
    (assets_dir / "og-card.svg").write_text(render_og_svg(cfg), encoding="utf-8")

    # Render all indexable pages
    pages = [
        ("index.html", "/", "weekly", "1.0", build_home(cfg)),
        ("features/index.html", "/features/", "weekly", "0.9", build_features(cfg)),
        ("pricing/index.html", "/pricing/", "weekly", "0.9", build_pricing(cfg)),
        ("faq/index.html", "/faq/", "monthly", "0.8", build_faq(cfg)),
        ("beta/index.html", "/beta/", "weekly", "0.9", build_beta(cfg)),
        ("privacy/index.html", "/privacy/", "monthly", "0.4", build_privacy(cfg)),
        ("terms/index.html", "/terms/", "monthly", "0.4", build_terms(cfg)),
    ]

    for rel, _route, _freq, _prio, html_out in pages:
        write_page(rel, html_out)

    # Render branded noindex 404 error page (excluded from sitemap.xml)
    write_page("404.html", build_404(cfg))

    sitemap_routes = [(route, freq, prio) for _rel, route, freq, prio, _h in pages]
    write_page("sitemap.xml", build_sitemap(cfg, sitemap_routes))
    write_page("robots.txt", build_robots(cfg))

    print(f"Built {len(pages)} pages + 404.html + sitemap.xml + robots.txt into {DIST_DIR}")


if __name__ == "__main__":
    main()
