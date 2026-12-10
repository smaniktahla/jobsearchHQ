"""Optional FastAPI integration for serving the statically built public marketing site.

This keeps authenticated app routes (`/api/*`, `/auth/*`, `/setup`, `/accept-invite`,
`/static/*`) completely intact while exposing the public marketing pages (`/welcome`,
`/features/`, `/pricing/`, `/faq/`, `/beta/`, `/privacy/`, `/terms/`, `/404.html`,
`/sitemap.xml`, `/robots.txt`, and `/assets/*`) whenever `marketing/dist/` is present.

Set `JSHQ_MARKETING_ROOT=1` to also serve the marketing landing page on `GET /` for
unauthenticated visitors while signed-in users go straight to `static/index.html`
(and `/app` always serves `static/index.html`). When unset (the default), `GET /`
continues to serve `static/index.html` directly for backwards compatibility.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

MARKETING_DIST = Path(__file__).resolve().parent / "marketing" / "dist"

_NON_MARKETING_404_PREFIXES = (
    "/api/",
    "/auth/",
    "/static/",
    "/assets/",
    "/openapi.json",
    "/docs",
    "/redoc",
)


def marketing_root_enabled() -> bool:
    return os.environ.get("JSHQ_MARKETING_ROOT", "").strip().lower() in ("1", "true", "yes", "on")


def _page_response(rel_path: str, status_code: int = 200) -> FileResponse:
    return FileResponse(
        MARKETING_DIST / rel_path,
        status_code=status_code,
        media_type="text/html; charset=utf-8",
    )


def _wants_html_404(request: Request) -> bool:
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.url.path
    if path == "/api" or any(path.startswith(prefix) for prefix in _NON_MARKETING_404_PREFIXES):
        return False
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept


def register_marketing_routes(app: FastAPI) -> None:
    """Attach public marketing routes when `marketing/dist/` exists."""
    if not (MARKETING_DIST / "index.html").is_file():
        return

    assets_dir = MARKETING_DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="marketing_assets")

    @app.get("/welcome", include_in_schema=False)
    def serve_marketing_home():
        return _page_response("index.html")

    for slug in ("features", "pricing", "faq", "beta", "privacy", "terms"):
        rel = f"{slug}/index.html"
        if not (MARKETING_DIST / rel).is_file():
            continue

        def _make_handler(page_rel: str):
            def _handler():
                return _page_response(page_rel)
            return _handler

        app.add_api_route(f"/{slug}/", _make_handler(rel), methods=["GET"], include_in_schema=False)
        app.add_api_route(
            f"/{slug}",
            (lambda target=f"/{slug}/": RedirectResponse(target, status_code=301)),
            methods=["GET"],
            include_in_schema=False,
        )

    if (MARKETING_DIST / "404.html").is_file():
        @app.get("/404.html", include_in_schema=False)
        def serve_marketing_404():
            return _page_response("404.html", status_code=404)

        @app.exception_handler(StarletteHTTPException)
        async def _marketing_http_exception_handler(request: Request, exc: StarletteHTTPException):
            if exc.status_code == 404 and _wants_html_404(request) and (MARKETING_DIST / "404.html").is_file():
                return _page_response("404.html", status_code=404)
            return await http_exception_handler(request, exc)

    @app.get("/sitemap.xml", include_in_schema=False)
    def serve_sitemap():
        return FileResponse(MARKETING_DIST / "sitemap.xml", media_type="application/xml; charset=utf-8")

    @app.get("/robots.txt", include_in_schema=False)
    def serve_robots():
        return FileResponse(MARKETING_DIST / "robots.txt", media_type="text/plain; charset=utf-8")


def serve_root_or_marketing(request: Request, is_authenticated: bool):
    """Helper for `GET /` when `JSHQ_MARKETING_ROOT=1`."""
    if marketing_root_enabled() and not is_authenticated and (MARKETING_DIST / "index.html").is_file():
        return _page_response("index.html")
    return FileResponse("static/index.html")
