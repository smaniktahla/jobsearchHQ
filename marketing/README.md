# Public Marketing Website (`marketing/`)

Zero-dependency static marketing site (100% config-driven for instant 1-file rebranding).

## Structure
- `brand.config.json` — Single source of truth for brand name, domain, canonical URLs, app links, contact email, and optional privacy-first analytics (`none`, `plausible`, or `cloudflare`).
- `src/` — Stylesheet (`styles.css`), progressive-enhancement JS (`site.js`), and vector favicon (`favicon.svg`).
- `build.py` — Builds complete static HTML pages, branded `404.html` (`noindex`), `assets/og-card.svg`, `sitemap.xml`, `robots.txt`, and `assets/` into `dist/`.
- `preview.py` — Local static preview server (with branded `404.html` fallback).
- `dist/` — Pre-built output ready for Cloudflare Pages, Nginx, S3/R2, or FastAPI mounting via `marketing_site.py`.

## Build & Local Preview
```bash
python3 marketing/build.py
python3 marketing/preview.py --port 8095
# Open http://127.0.0.1:8095/
```

## Rebranding / Changing Deployment URLs
1. Update `marketing/brand.config.json` (`brand.name`, `brand.shortName`, `brand.domain`, `brand.siteUrl`, `urls.appBaseUrl`, `contact.*`).
2. Rebuild: `python3 marketing/build.py`.
3. Validate: `pytest -q tests/test_marketing_site.py`.

## Cloudflare Pages Deployment
- **Build command:** `python3 marketing/build.py`
- **Build output directory:** `marketing/dist`
- **Root directory:** `/` (repo root)
