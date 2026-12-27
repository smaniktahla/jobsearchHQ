#!/bin/sh
# Author: Claude (Claude Code on AI1). Contributor: Codex. Staging-only end-to-end smoke test.
#
# Exercises the real sandboxed parser container (Codex's unmodified
# Dockerfile.inbox-parser / inbox_parser.py, built and run exactly as
# scripts/test_inbox_sandbox.sh does) through transport/relay_service.py's
# run_parser()/build_report(), without starting the relay's HTTP server or
# calling any live Cloudflare Worker. Requires Docker; no network egress
# beyond the local image build (--network=none is used throughout).
#
# This does NOT touch JSHQ's /internal/inbound-email/synthetic endpoint --
# that requires a running JSHQ instance with JSHQ_INBOX_SECRET set and the
# job-inbox feature enabled (see docs/job-inbox.md's own run instructions
# for scripts/smoke_inbox.py, which already covers that path end-to-end on
# the synthetic side). This script only proves the NEW relay logic that
# sits in front of it: parser invocation -> Report construction.
set -eu
cd "$(dirname "$0")/.."

image=jshq-inbox-parser:staging
tar cf - Dockerfile.inbox-parser inbox_parser.py |
  docker build --network=none -f Dockerfile.inbox-parser -t "$image" - >&2

JSHQ_RELAY_IMAGE="$image" python3 - <<'PY'
import os, sys
sys.path.insert(0, os.getcwd())
from transport.relay_service import run_parser, build_report

raw = (
    b"Subject: Synthetic job alert\n\n"
    b"Title: Engineer\nCompany: Example\nhttps://linkedin.com/jobs/view/123\n"
)
parsed = run_parser(raw)
assert parsed["state"] == "ok", parsed
assert parsed["candidates"][0]["source_job_id"] == "123", parsed

report = build_report(parsed, "jobs-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@inbox.example.invalid", "hr@example.test", True)
assert report["state"] == "ok"
assert report["recipient"] == "jobs-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@inbox.example.invalid"
assert len(report["event"]) == 64
assert len(report["fingerprint"]) == 64
print("OK: parser sandbox -> Report construction verified")
PY
