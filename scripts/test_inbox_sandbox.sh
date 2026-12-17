#!/bin/sh
# Author: Codex. Offline sandbox smoke test; never grant the app Docker access.
set -eu
cd "$(dirname "$0")/.."
image=jshq-inbox-parser:staging
tar cf - Dockerfile.inbox-parser inbox_parser.py |
  docker build --network=none -f Dockerfile.inbox-parser -t "$image" - >&2
name="jshq-sandbox-test-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
printf 'Subject: Synthetic job alert\n\nTitle: Engineer\nCompany: Example\nhttps://linkedin.com/jobs/view/123\n' |
  timeout --kill-after=1 10 docker run --rm --name "$name" --network none --read-only \
    --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges \
    --memory 128m --memory-swap 128m --cpus 1 --pids-limit 8 \
    --ulimit cpu=8:9 --ulimit core=0 --log-driver none -i "$image" |
  python3 -c 'import json,sys; m=json.load(sys.stdin); assert m["state"]=="ok" and m["candidates"][0]["source_job_id"]=="123"'
