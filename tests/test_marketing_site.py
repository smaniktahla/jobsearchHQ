"""Automated build, SEO, link, accessibility, content-hygiene, 404, brand-config,
and FastAPI route validation for the public marketing website."""

from __future__ import annotations

import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from bs4 import BeautifulSoup
from fastapi import FastAPI
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
MARKETING_DIR = REPO_ROOT / "marketing"
DIST_DIR = MARKETING_DIR / "dist"
CONFIG_PATH = MARKETING_DIR / "brand.config.json"

EXPECTED_PAGES = {
    "/": DIST_DIR / "index.html",
    "/features/": DIST_DIR / "features" / "index.html",
    "/pricing/": DIST_DIR / "pricing" / "index.html",
    "/faq/": DIST_DIR / "faq" / "index.html",
    "/beta/": DIST_DIR / "beta" / "index.html",
    "/privacy/": DIST_DIR / "privacy" / "index.html",
    "/terms/": DIST_DIR / "terms" / "index.html",
}

ERROR_PAGE_404 = DIST_DIR / "404.html"
ALL_HTML_PAGES = {**EXPECTED_PAGES, "/404.html": ERROR_PAGE_404}

KNOWN_APP_ROUTES = {"/auth/login", "/setup", "/accept-invite", "/docs"}


def _load_cfg() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _soup(path: Path) -> BeautifulSoup:
    return BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")


def test_build_script_runs_cleanly_and_outputs_all_artifacts():
    proc = subprocess.run(
        [sys.executable, str(MARKETING_DIR / "build.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Built 7 pages" in proc.stdout
    assert "404.html" in proc.stdout
    for path in ALL_HTML_PAGES.values():
        assert path.is_file() and path.stat().st_size > 1000, f"Missing or tiny page: {path}"
    assert (DIST_DIR / "sitemap.xml").is_file()
    assert (DIST_DIR / "robots.txt").is_file()
    for asset in ("styles.css", "site.js", "favicon.svg", "og-card.svg", "dashboard.png", "screenshot_search.png"):
        assert (DIST_DIR / "assets" / asset).is_file(), f"Missing built asset: {asset}"
    # Unused hardcoded-brand logo.png should not be copied into dist/assets/
    assert not (DIST_DIR / "assets" / "logo.png").exists()


def test_seo_metadata_uniqueness_and_canonicals():
    cfg = _load_cfg()
    site_url = cfg["brand"]["siteUrl"].rstrip("/")
    seen_titles: set[str] = set()
    seen_descs: set[str] = set()

    for route, path in EXPECTED_PAGES.items():
        soup = _soup(path)
        title = (soup.title.string or "").strip() if soup.title else ""
        assert title and len(title) <= 85, (route, title)
        assert title not in seen_titles, f"Duplicate title on {route}: {title}"
        seen_titles.add(title)

        desc_tag = soup.find("meta", attrs={"name": "description"})
        desc = (desc_tag.get("content") or "").strip() if desc_tag else ""
        assert 40 <= len(desc) <= 280, (route, desc)
        assert desc not in seen_descs, f"Duplicate description on {route}"
        seen_descs.add(desc)

        robots_tag = soup.find("meta", attrs={"name": "robots"})
        assert robots_tag and robots_tag.get("content") == "index, follow", route

        canon = soup.find("link", attrs={"rel": "canonical"})
        expected_canon = f"{site_url}/" if route == "/" else f"{site_url}{route}"
        assert canon and canon.get("href") == expected_canon, (route, canon)

        for prop in ("og:type", "og:site_name", "og:title", "og:description", "og:url", "og:image"):
            tag = soup.find("meta", attrs={"property": prop})
            assert tag and tag.get("content"), f"Missing {prop} on {route}"
        for name in ("twitter:card", "twitter:title", "twitter:description", "twitter:image"):
            tag = soup.find("meta", attrs={"name": name})
            assert tag and tag.get("content"), f"Missing {name} on {route}"


def test_404_page_structure_noindex_and_recovery_links():
    cfg = _load_cfg()
    soup = _soup(ERROR_PAGE_404)

    robots_tag = soup.find("meta", attrs={"name": "robots"})
    assert robots_tag and robots_tag.get("content") == "noindex"
    assert soup.find("link", attrs={"rel": "canonical"}) is None

    title = (soup.title.string or "").strip() if soup.title else ""
    assert "404" in title and cfg["brand"]["name"] in title

    main = soup.find("main", id="main-content")
    assert main is not None
    main_hrefs = {a["href"].strip() for a in main.find_all("a", href=True)}
    for required_dest in ("/", "/features/", "/beta/", "/faq/"):
        assert required_dest in main_hrefs, f"404.html missing recovery link to {required_dest}"

    support_email = cfg["contact"]["supportEmail"]
    assert f"mailto:{support_email}" in main_hrefs


def test_semantic_landmarks_and_accessibility():
    for route, path in ALL_HTML_PAGES.items():
        raw = path.read_text(encoding="utf-8")
        assert raw.startswith("<!DOCTYPE html>"), route
        soup = _soup(path)
        html_tag = soup.find("html")
        assert html_tag and html_tag.get("lang") == "en", route

        # Landmarks & skip link
        assert soup.find("header"), route
        assert soup.find("nav"), route
        main = soup.find("main", id="main-content")
        assert main, route
        assert soup.find("footer"), route
        skip = soup.find("a", class_="skip-link")
        assert skip and skip.get("href") == "#main-content", route

        # Mobile nav starts hidden for assistive tech until toggled
        mobile_nav = soup.find("nav", id="mobile-nav")
        assert mobile_nav and mobile_nav.has_attr("hidden"), route

        # Exactly one H1 per page
        h1s = soup.find_all("h1")
        assert len(h1s) == 1 and h1s[0].get_text(strip=True), (route, len(h1s))

        # Every image has an alt attribute; non-decorative images have descriptive alt text
        for img in soup.find_all("img"):
            assert img.has_attr("alt"), f"Image missing alt on {route}: {img}"
            if "brand-mark" not in (img.get("class") or []):
                assert len(img["alt"].strip()) >= 15, f"Short alt text on {route}: {img}"

        # Every labeled input/select/textarea has a matching <label for="...">
        for field in soup.select("input[id], select[id], textarea[id]"):
            fid = field["id"]
            assert soup.find("label", attrs={"for": fid}), f"Missing label for #{fid} on {route}"

        # ARIA tab controls point to real tabpanel IDs
        for tab in soup.select('[role="tab"]'):
            target_id = tab.get("aria-controls")
            assert target_id and soup.find(id=target_id, attrs={"role": "tabpanel"}), (route, target_id)


def test_internal_links_and_local_assets_resolve():
    for route, path in ALL_HTML_PAGES.items():
        soup = _soup(path)

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("http://", "https://", "mailto:", "#")):
                continue
            clean = href.split("#", 1)[0].split("?", 1)[0]
            if clean in KNOWN_APP_ROUTES:
                continue
            if clean in EXPECTED_PAGES:
                continue
            if clean == "/sitemap.xml":
                assert (DIST_DIR / "sitemap.xml").is_file()
                continue
            raise AssertionError(f"Unresolved internal href '{href}' on {route}")

        for el in soup.find_all(["img", "script", "link"]):
            attr = "href" if el.name == "link" else "src"
            val = (el.get(attr) or "").strip()
            if not val or val.startswith(("http://", "https://")):
                continue
            if val.startswith("/assets/"):
                rel = val.lstrip("/")
                assert (DIST_DIR / rel).is_file(), f"Missing asset '{val}' referenced on {route}"


def test_sitemap_and_robots_valid():
    cfg = _load_cfg()
    site_url = cfg["brand"]["siteUrl"].rstrip("/")

    tree = ET.parse(DIST_DIR / "sitemap.xml")
    root = tree.getroot()
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    locs = {el.text.strip() for el in root.findall("s:url/s:loc", ns) if el.text}
    expected_locs = {f"{site_url}/" if r == "/" else f"{site_url}{r}" for r in EXPECTED_PAGES}
    assert locs == expected_locs
    assert not any("404" in loc for loc in locs)

    robots = (DIST_DIR / "robots.txt").read_text(encoding="utf-8")
    assert "User-agent: *" in robots
    assert "Allow: /" in robots
    for disallowed in ("/api/", "/auth/", "/setup", "/accept-invite"):
        assert f"Disallow: {disallowed}" in robots
    assert f"Sitemap: {site_url}/sitemap.xml" in robots


def test_jsonld_structured_data():
    home_ld = [
        json.loads(s.string)
        for s in _soup(EXPECTED_PAGES["/"]).find_all("script", attrs={"type": "application/ld+json"})
    ]
    types = {item["@type"] for item in home_ld}
    assert "SoftwareApplication" in types
    assert "FAQPage" in types

    faq_ld = [
        json.loads(s.string)
        for s in _soup(EXPECTED_PAGES["/faq/"]).find_all("script", attrs={"type": "application/ld+json"})
    ]
    assert any(item["@type"] == "FAQPage" and len(item["mainEntity"]) >= 6 for item in faq_ld)


def test_content_hygiene_no_retired_jargon_or_redacted_screenshot():
    for route, path in ALL_HTML_PAGES.items():
        text = path.read_text(encoding="utf-8")
        assert "w2_sniper" not in text.lower(), f"Internal jargon leaked on {route}"
        assert "sniper" not in text.lower(), f"Retired 'Sniper' wording leaked on {route}"
        assert "company-research.png" not in text, f"Redacted screenshot must not be published on {route}"
    for src_file in (MARKETING_DIR / "src").iterdir():
        if src_file.is_file():
            src_text = src_file.read_text(encoding="utf-8")
            assert "w2_sniper" not in src_text.lower(), src_file.name
            assert "sniper" not in src_text.lower(), src_file.name
    assert not (DIST_DIR / "assets" / "company-research.png").exists()


def test_brand_config_centralization_rebrands_cleanly(monkeypatch, tmp_path):
    import marketing.build as builder

    custom_cfg = _load_cfg()
    custom_cfg["brand"]["name"] = "RoleTriage"
    custom_cfg["brand"]["shortName"] = "RT"
    custom_cfg["brand"]["tagline"] = "Triage roles faster. Apply with precision."
    custom_cfg["brand"]["domain"] = "roletriage.com"
    custom_cfg["brand"]["siteUrl"] = "https://roletriage.com"
    custom_cfg["brand"]["copyrightHolder"] = "RoleTriage Labs"
    custom_cfg["urls"]["appBaseUrl"] = "https://app.roletriage.com"
    custom_cfg["urls"]["githubRepoUrl"] = "https://github.com/roletriage/roletriage-app"
    custom_cfg["urls"]["issuesUrl"] = "https://github.com/roletriage/roletriage-app/issues"
    custom_cfg["contact"]["betaEmail"] = "beta@roletriage.com"
    custom_cfg["contact"]["supportEmail"] = "support@roletriage.com"
    custom_cfg["contact"]["privacyEmail"] = "privacy@roletriage.com"
    custom_cfg["beta"]["statusLabel"] = "Early Access"

    out_dir = tmp_path / "dist"
    cfg_file = tmp_path / "brand.config.json"
    cfg_file.write_text(json.dumps(custom_cfg), encoding="utf-8")

    monkeypatch.setattr(builder, "CONFIG_PATH", cfg_file)
    monkeypatch.setattr(builder, "DIST_DIR", out_dir)
    builder.main()

    generated_html = [
        out_dir / "index.html",
        out_dir / "features" / "index.html",
        out_dir / "pricing" / "index.html",
        out_dir / "faq" / "index.html",
        out_dir / "beta" / "index.html",
        out_dir / "privacy" / "index.html",
        out_dir / "terms" / "index.html",
        out_dir / "404.html",
    ]
    all_text_outputs = generated_html + [
        out_dir / "assets" / "og-card.svg",
        out_dir / "sitemap.xml",
        out_dir / "robots.txt",
    ]

    forbidden_legacy_strings = (
        "Job Search HQ",
        "jobsearchhq.example",
        "beta@jobsearchhq.example",
        "support@jobsearchhq.example",
        "privacy@jobsearchhq.example",
        "cd jobsearchHQ",
    )

    for artifact in all_text_outputs:
        content = artifact.read_text(encoding="utf-8")
        for legacy in forbidden_legacy_strings:
            assert legacy not in content, f"Hardcoded legacy string '{legacy}' leaked into {artifact.name}"

    for page in generated_html:
        content = page.read_text(encoding="utf-8")
        assert "RoleTriage" in content, page
        assert "RoleTriage Labs" in content, page
        assert "Early Access" in content, page
        assert 'href="https://app.roletriage.com/auth/login"' in content, page
        assert 'content="https://roletriage.com/assets/og-card.svg"' in content, page

    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "Triage roles faster. Apply with precision." in index_html
    assert 'href="https://roletriage.com/"' in index_html
    assert "cd roletriage-app" in index_html

    features_html = (out_dir / "features" / "index.html").read_text(encoding="utf-8")
    assert 'href="https://app.roletriage.com/docs"' in features_html

    beta_html = (out_dir / "beta" / "index.html").read_text(encoding="utf-8")
    assert 'data-brand="RoleTriage"' in beta_html
    assert "beta@roletriage.com" in beta_html
    assert "https://app.roletriage.com/setup" in beta_html
    assert "https://app.roletriage.com/accept-invite" in beta_html
    assert "cd roletriage-app" in beta_html

    assert "privacy@roletriage.com" in (out_dir / "privacy" / "index.html").read_text(encoding="utf-8")
    assert "support@roletriage.com" in (out_dir / "terms" / "index.html").read_text(encoding="utf-8")

    not_found_html = (out_dir / "404.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex">' in not_found_html
    assert "roletriage.com" in not_found_html
    assert "support@roletriage.com" in not_found_html

    og_svg = (out_dir / "assets" / "og-card.svg").read_text(encoding="utf-8")
    assert "RoleTriage" in og_svg
    assert "Triage roles faster. Apply with precision." in og_svg
    assert "roletriage.com" in og_svg
    assert "EARLY ACCESS" in og_svg

    sitemap_xml = (out_dir / "sitemap.xml").read_text(encoding="utf-8")
    assert "https://roletriage.com/" in sitemap_xml
    assert "https://roletriage.com/features/" in sitemap_xml
    assert "404" not in sitemap_xml

    robots_txt = (out_dir / "robots.txt").read_text(encoding="utf-8")
    assert "Sitemap: https://roletriage.com/sitemap.xml" in robots_txt


def test_fastapi_marketing_site_integration(monkeypatch):
    import marketing_site

    app = FastAPI()
    marketing_site.register_marketing_routes(app)
    client = TestClient(app)

    for path in ("/welcome", "/features/", "/pricing/", "/faq/", "/beta/", "/privacy/", "/terms/"):
        r = client.get(path)
        assert r.status_code == 200, path
        assert "text/html" in r.headers["content-type"]

    r_redir = client.get("/privacy", follow_redirects=False)
    assert r_redir.status_code == 301 and r_redir.headers["location"] == "/privacy/"

    # Direct /404.html and browser HTML misses serve the branded noindex 404 page
    r_404_direct = client.get("/404.html")
    assert r_404_direct.status_code == 404
    assert "text/html" in r_404_direct.headers["content-type"]
    assert '<meta name="robots" content="noindex">' in r_404_direct.text

    r_404_html = client.get("/does-not-exist-yet", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r_404_html.status_code == 404
    assert "text/html" in r_404_html.headers["content-type"]
    assert '<meta name="robots" content="noindex">' in r_404_html.text

    # API routes must keep JSON 404 responses regardless of Accept header
    r_404_api = client.get("/api/does-not-exist", headers={"Accept": "text/html"})
    assert r_404_api.status_code == 404
    assert "application/json" in r_404_api.headers["content-type"]
    assert r_404_api.json() == {"detail": "Not Found"}

    assert client.get("/sitemap.xml").status_code == 200
    assert client.get("/robots.txt").status_code == 200
    assert client.get("/assets/styles.css").status_code == 200

    # Verify default root flag behavior vs opt-in JSHQ_MARKETING_ROOT=1
    monkeypatch.delenv("JSHQ_MARKETING_ROOT", raising=False)
    assert marketing_site.marketing_root_enabled() is False
    resp_default = marketing_site.serve_root_or_marketing(None, is_authenticated=False)
    assert str(resp_default.path).endswith("static/index.html")

    monkeypatch.setenv("JSHQ_MARKETING_ROOT", "1")
    assert marketing_site.marketing_root_enabled() is True
    resp_unauth = marketing_site.serve_root_or_marketing(None, is_authenticated=False)
    assert str(resp_unauth.path).endswith("marketing/dist/index.html")
    resp_auth = marketing_site.serve_root_or_marketing(None, is_authenticated=True)
    assert str(resp_auth.path).endswith("static/index.html")


# Author: Codex
def test_hosted_free_tier_and_self_hosting():
    for route in ("/", "/pricing/"):
        page = BeautifulSoup(EXPECTED_PAGES[route].read_text(), "html.parser")
        cards = page.select(".pricing-card")
        assert [card.h3.get_text(strip=True) for card in cards] == ["Free Tier", "Self-Hosted"]
        assert "20 jobs per day" in cards[0].text
        assert cards[0].text.count("5 jobs per day") == 2
        assert "AI included" in cards[0].text
        assert "Managed Commercial" not in str(page)
