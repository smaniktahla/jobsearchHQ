#!/usr/bin/env python3
"""Local HTTP preview server for the built marketing site (`marketing/dist`).

Usage:
    python3 marketing/preview.py --port 8095
"""

from __future__ import annotations

import argparse
import functools
import http.server
import socketserver
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"


def main() -> None:
    parser = argparse.ArgumentParser(description="Preview the JSHQ public marketing site locally.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8095, help="Bind port (default: 8095)")
    args = parser.parse_args()

    if not (DIST_DIR / "index.html").is_file():
        raise SystemExit("marketing/dist/index.html not found. Run `python3 marketing/build.py` first.")

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DIST_DIR))
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((args.host, args.port), handler) as httpd:
        print(f"Serving {DIST_DIR} at http://{args.host}:{args.port}/ (Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


if __name__ == "__main__":
    main()
