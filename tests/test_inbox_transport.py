"""Author: Codex. Run the staging JS handler, Python relay and app ingress offline."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import inbox_api
import inbox_store as store
from transport import relay_service as relay

ROOT = Path(__file__).parents[1]
HANDLER = """
import worker from './transport/worker/worker.js';
import {readFileSync} from 'node:fs';
const raw=readFileSync(0);
const env={JSHQ_RELAY_SECRET:'x'.repeat(32), RELAY_BASE_URL:'https://relay.invalid'};
let queued;
env.RETRY_QUEUE={send:async data=>{queued=data}};
globalThis.fetch=async (url,opts)=>{
  if(url!=='https://relay.invalid/relay/inbound'||opts.redirect!=='manual') throw Error();
  console.log(JSON.stringify({headers:opts.headers,raw:Buffer.from(opts.body).toString('base64')}));
  return new Response(null,{status:queued?200:503});
};
await worker.email({to:process.argv[1],from:'hr@example.test',rawSize:raw.length,
  headers:new Headers({'ARC-Authentication-Results':'spf=pass; dkim=pass'}),
  raw:new Blob([raw]).stream(),setReject:()=>{throw Error('rejected')}},env);
let ack=false;
await worker.queue({messages:[{body:queued,ack(){ack=true},retry(){throw Error()}}]},env);
if(!ack) throw Error();
"""


def test_worker_to_app(monkeypatch):
    import base64

    node = shutil.which("node")
    if not node or int(subprocess.check_output([node, "-v"]).split(b".")[0][1:]) < 22:
        pytest.skip("Requires Node 22+")
    for key, value in dict(
        JSHQ_INBOX_MODE="synthetic",
        JSHQ_INBOX_USERS="demo",
        JSHQ_INBOX_SECRET="y" * 32,
        JSHQ_RELAY_SECRET="x" * 32,
        JSHQ_INBOX_BASE_URL="https://app.invalid",
    ).items():
        monkeypatch.setenv(key, value)
    generation, lookup = store.new_alias()
    recipient = store.address(generation)
    with store.transaction() as db:
        db.execute(
            "INSERT INTO aliases(uid,generation,lookup,active) VALUES(?,?,?,1)",
            ("demo", generation, lookup),
        )
        db.execute(
            "INSERT INTO senders(uid,email,verified) VALUES(?,?,1)",
            ("demo", "hr@example.test"),
        )
    raw = (
        ROOT / "tests/fixtures/job_inbox/synthetic/linkedin_daily.eml"
    ).read_bytes() + b"\r\n\xc3\xa9\r\n"
    output = subprocess.check_output(
        [node, "--input-type=module", "-e", HANDLER, recipient],
        input=raw,
        cwd=ROOT,
        timeout=10,
    )
    calls = [json.loads(x) for x in output.splitlines()]
    assert len(calls) == 2
    app = FastAPI()
    app.include_router(inbox_api.router)
    ingress = TestClient(app)
    client = TestClient(relay.app)

    def send(url, content, headers, timeout):
        assert url == "https://app.invalid/internal/inbound-email/synthetic"
        return ingress.post(
            "/internal/inbound-email/synthetic", content=content, headers=headers
        )

    monkeypatch.setattr(relay.httpx, "post", send)
    if not os.getenv("JSHQ_TEST_RELAY_DOCKER"):

        def parse(data):
            return json.loads(
                subprocess.check_output(
                    [sys.executable, "-I", "-B", str(ROOT / "inbox_parser.py")],
                    input=data,
                    timeout=10,
                )
            )

        monkeypatch.setattr(relay, "run_parser", parse)
    for call in calls:
        assert base64.b64decode(call["raw"]) == raw
        headers = call["headers"]
        assert (
            client.post("/relay/inbound", headers=headers, content=raw).status_code
            == 200
        )
        headers["x-relay-envelope"] = headers["x-relay-envelope"].replace(
            "hr@", "other@"
        )
        assert (
            client.post("/relay/inbound", headers=headers, content=raw).status_code
            == 401
        )
    with store.transaction() as db:
        assert (
            db.execute("SELECT count(*) FROM messages WHERE uid='demo'").fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT count(*) FROM candidates WHERE uid='demo'").fetchone()[0]
            == 2
        )


def test_external_corpus(monkeypatch, tmp_path):
    from scripts.measure_inbox_fixtures import measure

    with pytest.raises(ValueError):
        measure(held_out=ROOT)
    manifest = tmp_path / "expected.json"
    expected = {"state": "junk", "candidates": []}
    manifest.write_text(json.dumps({"../private": expected}))
    with pytest.raises(ValueError):
        measure(held_out=tmp_path)
    manifest.write_text(json.dumps({"case_001": expected}))
    (tmp_path / "case_001.eml").write_bytes(b"synthetic")
    monkeypatch.setattr(relay, "run_parser", lambda _: expected)
    result = measure(held_out=tmp_path)
    assert result["exact_messages"] == 1 and result["corpus"] == "external"
    assert not result["mismatches"]
