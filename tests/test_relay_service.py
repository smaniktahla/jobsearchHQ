"""Author: Claude (Claude Code on AI1). Contributor: Codex. Mocked tests for transport/relay_service.py.

Docker and the JSHQ ingress HTTP call are both mocked here, so this suite
runs anywhere without a real container runtime or a running JSHQ instance.
For a real end-to-end run against the actual sandboxed parser container
and a live (test-mode) JSHQ instance, see scripts/test_relay_sandbox.sh.
"""

import hashlib
import hmac
import json
import os
import time
from unittest import mock

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("JSHQ_RELAY_SECRET", "x" * 32)
os.environ.setdefault("JSHQ_INBOX_SECRET", "y" * 32)
os.environ.setdefault("JSHQ_INBOX_BASE_URL", "http://jshq.test")

import transport.relay_service as relay  # noqa: E402

client = TestClient(relay.app)

SYNTHETIC_RAW = b"Subject: Synthetic job alert\n\nTitle: Engineer\nCompany: Example\nhttps://linkedin.com/jobs/view/123\n"
PARSED_OK = {
    "state": "ok",
    "reason": "parsed",
    "candidates": [
        {
            "title": "Engineer",
            "company": "Example",
            "url": "https://linkedin.com/jobs/view/123",
            "source": "linkedin.com",
            "description": "",
            "complete": True,
            "confidence": "high",
            "requisition_id": "",
            "source_job_id": "123",
            "location": "",
            "description_kind": "none",
            "method": "mail-v1",
            "evidence": "",
            "review_reasons": [],
        }
    ],
}


def _sign(secret: str, stamp: str, body: bytes) -> str:
    return hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def _worker_headers(body: bytes, recipient="jobs-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@inbox.example.invalid", sender="hr@example.test"):
    envelope = json.dumps({"recipient": recipient, "sender": sender, "authenticated": True})
    stamp = str(int(time.time()))
    sig = _sign(os.environ["JSHQ_RELAY_SECRET"], stamp, envelope.encode() + b"\n" + body)
    return {
        "x-relay-envelope": envelope,
        "x-relay-time": stamp,
        "x-relay-signature": sig,
    }


def test_rejects_bad_worker_signature():
    resp = client.post(
        "/relay/inbound",
        content=SYNTHETIC_RAW,
        headers={
            "x-relay-envelope": json.dumps({"recipient": "jobs-x@inbound.staging.invalid", "sender": "a@b.test", "authenticated": True}),
            "x-relay-time": str(int(time.time())),
            "x-relay-signature": "0" * 64,
        },
    )
    assert resp.status_code == 401


def test_rejects_stale_timestamp():
    body = SYNTHETIC_RAW
    stamp = str(int(time.time()) - 1000)
    sig = _sign(os.environ["JSHQ_RELAY_SECRET"], stamp, body)
    resp = client.post(
        "/relay/inbound",
        content=body,
        headers={
            "x-relay-envelope": json.dumps({"recipient": "jobs-x@inbound.staging.invalid", "sender": "a@b.test", "authenticated": True}),
            "x-relay-time": stamp,
            "x-relay-signature": sig,
        },
    )
    assert resp.status_code == 401


def test_rejects_oversized_body():
    big = b"a" * (relay.RAW_LIMIT + 1)
    resp = client.post("/relay/inbound", content=big, headers=_worker_headers(big))
    assert resp.status_code == 413


@mock.patch("transport.relay_service.submit_report")
@mock.patch("transport.relay_service.run_parser")
def test_happy_path_invokes_parser_and_submits_report(mock_run_parser, mock_submit):
    mock_run_parser.return_value = PARSED_OK
    mock_submit.return_value = mock.Mock(status_code=204)

    resp = client.post("/relay/inbound", content=SYNTHETIC_RAW, headers=_worker_headers(SYNTHETIC_RAW))

    assert resp.status_code == 200
    assert resp.json()["state"] == "ok"
    mock_run_parser.assert_called_once_with(SYNTHETIC_RAW)
    (report_arg, base_url_arg, secret_arg), _ = mock_submit.call_args
    assert report_arg["state"] == "ok"
    assert report_arg["recipient"] == "jobs-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@inbox.example.invalid"
    assert report_arg["sender"] == "hr@example.test"
    assert report_arg["authenticated"] is True
    assert len(report_arg["event"]) == 64
    assert len(report_arg["fingerprint"]) == 64
    assert report_arg["candidates"] == PARSED_OK["candidates"]


@mock.patch("transport.relay_service.submit_report")
@mock.patch("transport.relay_service.run_parser")
def test_jshq_disabled_maps_to_503(mock_run_parser, mock_submit):
    mock_run_parser.return_value = PARSED_OK
    mock_submit.return_value = mock.Mock(status_code=404)

    resp = client.post("/relay/inbound", content=SYNTHETIC_RAW, headers=_worker_headers(SYNTHETIC_RAW))
    assert resp.status_code == 503


@mock.patch("transport.relay_service.subprocess.run")
def test_parser_timeout_maps_to_502(mock_run):
    import subprocess as sp

    mock_run.side_effect = sp.TimeoutExpired(cmd="docker", timeout=12)
    with pytest.raises(Exception) as excinfo:
        relay.run_parser(SYNTHETIC_RAW)
    assert "502" in str(excinfo.value) or getattr(excinfo.value, "status_code", None) == 502


def test_build_report_matches_inbox_api_report_schema():
    report = relay.build_report(PARSED_OK, "jobs-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa@inbox.example.invalid", "hr@example.test", True)
    required = {"recipient", "sender", "authenticated", "event", "fingerprint", "state", "candidates"}
    assert required == set(report.keys())
    assert len(report["event"]) == 64 and all(c in "0123456789abcdef" for c in report["event"])
    assert len(report["fingerprint"]) == 64 and all(c in "0123456789abcdef" for c in report["fingerprint"])
