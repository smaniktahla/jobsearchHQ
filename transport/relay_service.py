"""Author: Claude (Claude Code on AI1). Staging-only inbound-email relay.

Contributor: Codex. Staging Worker interoperability.

Receives validated email bytes from the Cloudflare Worker edge (see
transport/worker/worker.js), runs them through the existing, UNMODIFIED
sandboxed parser container (Dockerfile.inbox-parser / inbox_parser.py,
invoked exactly as scripts/test_inbox_sandbox.sh does), and submits a
signed Report to the existing, UNMODIFIED synthetic ingress endpoint
(POST /internal/inbound-email/synthetic in inbox_api.py).

This process is the ONLY component in this design that touches the Docker
socket. The main JSHQ app (main.py) never gets Docker access, matching the
standing rule in scripts/test_inbox_sandbox.sh: "never grant the app Docker
access." This relay also never imports inbox_store or inbox_api directly —
it talks to JSHQ only over the same authenticated HTTP contract the
offline test harness (scripts/smoke_inbox.py) already uses, so nothing
about the core parser or the Job Inbox app is modified or duplicated.

Nothing received here is ever written to disk. Raw bytes live in memory for
one request and are discarded when the request completes, win or lose.

Required environment variables:
  JSHQ_RELAY_SECRET   HMAC secret shared with the Cloudflare Worker only.
                       Independent of JSHQ_INBOX_SECRET (isolates this
                       relay's signing identity from both the parser and
                       the app, per docs/job-inbox.md ADR1).
  JSHQ_INBOX_SECRET    Same secret inbox_api.py's synthetic endpoint already
                       requires. This relay must hold it too, to submit
                       Reports the existing endpoint will accept.
  JSHQ_INBOX_BASE_URL  Base URL of the JSHQ app, e.g. http://jobsearch-v2:8000
  JSHQ_RELAY_IMAGE     Parser sandbox image tag (default jshq-inbox-parser:staging)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import time
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

RAW_LIMIT = 512 * 1024  # mirrors inbox_api.py's 524288-byte ingress cap
REPLAY_WINDOW_SECONDS = 300
DOCKER_TIMEOUT_SECONDS = 12

app = FastAPI(title="jshq-inbound-relay", docs_url=None, redoc_url=None)


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _now() -> int:
    return int(time.time())


def _sign(secret: bytes, stamp: str, body: bytes) -> str:
    return hmac.new(secret, stamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify_worker_signature(request_headers, body: bytes) -> None:
    """Validate the Worker's own HMAC, independent of JSHQ_INBOX_SECRET."""
    sig = request_headers.get("x-relay-signature", "")
    stamp = request_headers.get("x-relay-time", "")
    if not re.fullmatch("[a-f0-9]{64}", sig):
        raise HTTPException(401, "bad signature format")
    if not re.fullmatch("[0-9]{10}", stamp) or abs(_now() - int(stamp)) > REPLAY_WINDOW_SECONDS:
        raise HTTPException(401, "stale or malformed timestamp")
    envelope = request_headers.get("x-relay-envelope", "").encode("utf-8")
    expected = _sign(_env("JSHQ_RELAY_SECRET").encode(), stamp, envelope + b"\n" + body)
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "signature mismatch")


def run_parser(raw: bytes, image: str | None = None) -> dict[str, Any]:
    """Run the existing sandboxed parser container, byte-for-byte the same
    invocation as scripts/test_inbox_sandbox.sh. No code from
    inbox_parser.py is reimplemented or modified here."""
    image = image or os.environ.get("JSHQ_RELAY_IMAGE", "jshq-inbox-parser:staging")
    name = f"jshq-relay-{os.getpid()}-{os.urandom(8).hex()}"
    cmd = [
        "timeout", "--kill-after=1", str(DOCKER_TIMEOUT_SECONDS),
        "docker", "run", "--rm", "--name", name,
        "--network", "none", "--read-only",
        "--user", "65534:65534", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "128m", "--memory-swap", "128m", "--cpus", "1",
        "--pids-limit", "8", "--ulimit", "cpu=8:9", "--ulimit", "core=0",
        "--log-driver", "none", "-i", image,
    ]
    try:
        result = subprocess.run(
            cmd, input=raw, capture_output=True, timeout=DOCKER_TIMEOUT_SECONDS + 2,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(502, "parser sandbox timed out") from None
    if result.returncode != 0:
        raise HTTPException(502, "parser sandbox failed")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise HTTPException(502, "parser sandbox returned invalid JSON") from None


def build_report(parsed: dict[str, Any], recipient: str, sender: str, authenticated: bool) -> dict[str, Any]:
    """Shape the parser's output into the exact Report JSON inbox_api.py's
    ingress endpoint validates. Field names match inbox_api.Card/Report
    one-for-one; no new fields are invented."""
    state = parsed.get("state", "blocked")
    candidates = parsed.get("candidates", [])
    fingerprint_src = json.dumps(candidates, sort_keys=True).encode() + recipient.encode() + sender.encode()
    event = hashlib.sha256(f"{recipient}:{sender}:{_now()}:{os.urandom(8).hex()}".encode()).hexdigest()
    fingerprint = hashlib.sha256(fingerprint_src).hexdigest()
    return {
        "recipient": recipient,
        "sender": sender,
        "authenticated": authenticated,
        "event": event,
        "fingerprint": fingerprint,
        "state": state,
        "candidates": candidates,
    }


def submit_report(report: dict[str, Any], base_url: str, secret: str) -> httpx.Response:
    body = json.dumps(report).encode()
    stamp = str(_now())
    sig = _sign(secret.encode(), stamp, body)
    return httpx.post(
        f"{base_url.rstrip('/')}/internal/inbound-email/synthetic",
        content=body,
        headers={
            "content-type": "application/json",
            "x-inbox-time": stamp,
            "x-inbox-signature": sig,
        },
        timeout=10.0,
    )


class RelayEnvelope(BaseModel):
    recipient: str = Field(max_length=254)
    sender: str = Field(max_length=254)
    authenticated: bool


@app.post("/relay/inbound", include_in_schema=False)
async def relay_inbound(request: Request):
    """Receives (envelope headers, raw email) from the Cloudflare Worker.
    Never trusts the envelope's authenticated flag beyond what the Worker's
    own signature attests to; never persists raw bytes to disk."""
    raw_header = request.headers.get("x-relay-envelope", "")
    try:
        envelope = RelayEnvelope.model_validate_json(raw_header)
    except Exception:
        raise HTTPException(400, "invalid envelope header") from None

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > RAW_LIMIT:
            raise HTTPException(413, "message too large")
        body.extend(chunk)
    raw = bytes(body)

    verify_worker_signature(request.headers, raw)

    parsed = run_parser(raw)
    report = build_report(parsed, envelope.recipient, envelope.sender, envelope.authenticated)

    resp = submit_report(report, _env("JSHQ_INBOX_BASE_URL"), _env("JSHQ_INBOX_SECRET"))
    if resp.status_code == 404:
        raise HTTPException(503, "Job Inbox feature disabled on JSHQ side")
    if resp.status_code != 204:
        raise HTTPException(502, f"JSHQ ingress rejected report: {resp.status_code}")
    return {"state": report["state"]}


@app.get("/relay/healthz", include_in_schema=False)
def healthz():
    return {"ok": True}
