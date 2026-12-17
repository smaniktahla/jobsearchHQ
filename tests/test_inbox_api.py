"""Author: Codex. Only synthetic deliveries. No provider or outbound network."""

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import inbox_api as api
import inbox_parser
import inbox_store as store
import storage

SECRET = "fixture-only-" * 4
SENDER = "synthetic@example.test"
ALERT = b"Subject: Job alert\n\nTitle: Engineer\nCompany: Example\nhttps://linkedin.com/jobs/view/123"
ROOT = "/api/job-inbox"
HOOK = "/internal/inbound-email/synthetic"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("JSHQ_INBOX_MODE", "synthetic")
    monkeypatch.setenv("JSHQ_INBOX_USERS", "alice,bob")
    monkeypatch.setenv("JSHQ_INBOX_SECRET", SECRET)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user] = lambda: SimpleNamespace(
        id=app.state.uid
    )
    app.state.uid = "alice"
    with TestClient(app, headers={"X-Job-Inbox": "1"}) as c:
        yield c


def provision(c):
    addr = c.post(ROOT + "/enable").json()["address"]
    assert addr == c.post(ROOT + "/enable").json()["address"]
    assert c.post(ROOT + "/senders/verify", json={"email": SENDER}).is_success
    uid = c.app.state.uid
    with store.transaction() as db:
        nonce = db.execute("SELECT token FROM senders WHERE uid=?", (uid,)).fetchone()[
            0
        ]
    body = {"email": SENDER, "token": api.proof(uid, SENDER, nonce)}
    assert c.post(ROOT + "/senders/confirm", json=body).is_success
    assert c.post(ROOT + "/senders/confirm", json=body).status_code == 400
    return addr


def report(addr, raw=ALERT):
    parsed = inbox_parser.parse(raw)
    return {
        "recipient": addr,
        "sender": SENDER,
        "authenticated": True,
        "event": store.digest(addr + str(raw)),
        "fingerprint": hashlib.sha256(raw).hexdigest(),
        "state": parsed["state"],
        "candidates": parsed["candidates"],
    }


def submit(c, data, secret=SECRET, age=0):
    body = json.dumps(data).encode()
    ts = str(store.now() - age)
    sig = hmac.new(
        secret.encode(), ts.encode() + b"." + body, hashlib.sha256
    ).hexdigest()
    return c.post(
        HOOK, content=body, headers={"X-Inbox-Signature": sig, "X-Inbox-Time": ts}
    ).status_code


def messages(c):
    return c.get(ROOT + "/messages").json()["messages"]


def test_disabled_and_trust(client, monkeypatch):
    c = client
    monkeypatch.delenv("JSHQ_INBOX_MODE")
    assert c.get(ROOT + "/settings").status_code == 404
    assert c.post(HOOK).status_code == 404
    monkeypatch.setenv("JSHQ_INBOX_MODE", "synthetic")
    assert c.post(ROOT + "/enable", headers={"X-Job-Inbox": "0"}).status_code == 403
    addr = provision(c)
    data = report(addr)
    assert submit(c, data, "incorrect") == 401
    assert submit(c, data, age=301) == 401
    assert submit(c, dict(data, uid="bob")) == 400
    assert submit(c, dict(data, authenticated=False)) == 204
    assert submit(c, dict(data, sender="other@example.test")) == 204
    assert (
        submit(c, dict(data, candidates=[dict(data["candidates"][0], reviewed=True)]))
        == 400
    )
    assert (
        submit(
            c,
            dict(
                data, candidates=[dict(data["candidates"][0], url="http://127.0.0.1")]
            ),
        )
        == 400
    )
    assert not messages(c)
    assert c.post(ROOT + "/rotate").json()["address"] != addr
    assert submit(c, data) == 204 and not messages(c)


def test_review_tenant_delete_and_replay(client):
    c = client
    data = report(provision(c))
    assert submit(c, data) == submit(c, data) == 204
    assert submit(c, dict(data, event=store.digest("new event"))) == 204
    assert len(messages(c)) == 1
    c.post(ROOT + "/pause")
    assert not store.work_once()
    c.post(ROOT + "/enable")
    assert store.work_once()
    (msg,) = messages(c)
    assert msg["review"] == 1 and msg["state"] == "review"
    path = ROOT + "/messages/" + msg["id"]
    candidate = c.get(path).json()["candidates"][0]
    edit = {
        "candidates": [{"id": candidate["id"], "title": "Updated", "company": "Acme"}]
    }
    c.app.state.uid = "bob"
    assert not messages(c)
    assert c.get(path).status_code == 404
    assert c.post(path + "/import", json=edit).status_code == 404
    c.post(ROOT + "/messages/bulk-delete", json={"ids": [msg["id"]]})
    c.app.state.uid = "alice"
    for _ in range(2):
        result = c.post(path + "/import", json=edit).json()
        assert result["imported"] == 1
    job_id = result["candidates"][0]["job_id"]
    c.post(ROOT + "/messages/bulk-delete", json={"ids": [msg["id"]]})
    assert submit(c, data) == 204 and not messages(c)
    assert storage.load_job("alice", job_id).title == "Updated"
    assert storage.load_job("bob", job_id) is None


def test_concurrent_recovery_and_purge(client, monkeypatch):
    import inbox_import

    c = client
    data = report(provision(c))
    c.post(ROOT + "/settings", json={"auto_import": True})
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(store.accept, [api.Report(**data)] * 4)) == [204] * 4
    assert len(messages(c)) == 1
    original = inbox_import.import_candidate

    def crash(*args):
        original(*args)
        raise OSError("after durable save")

    monkeypatch.setattr(inbox_import, "import_candidate", crash)
    store.work_once()
    assert messages(c)[0]["state"] == "queued"
    t = store.now()
    monkeypatch.setattr(store, "now", lambda: t + 90)
    monkeypatch.setattr(inbox_import, "import_candidate", original)
    assert store.work_once()
    assert messages(c)[0]["imported"] == 1
    assert len(storage.load_intake_dedup_index("alice")) == 1
    monkeypatch.setattr(store, "now", lambda: t + 15 * store.DAY)
    assert messages(c)[0]["sender"] == ""
    assert messages(c)[0]["imported"] == 1
    monkeypatch.setattr(store, "now", lambda: t + 31 * store.DAY)
    assert not messages(c)
    store.forget("alice")
    assert not c.get(ROOT + "/settings").json()["address"]


def test_junk_limits_queue_and_backoff(client, monkeypatch):
    c = client
    addr = provision(c)
    assert submit(c, report(addr, b"Subject: Hello\n\nGreetings")) == 204
    assert messages(c)[0]["state"] == "junk"
    monkeypatch.setenv("JSHQ_INBOX_QUEUE", "0")
    assert submit(c, report(addr)) == 503
    monkeypatch.setenv("JSHQ_INBOX_QUEUE", "1")
    monkeypatch.setenv("JSHQ_INBOX_MESSAGES", "1")
    assert submit(c, report(addr)) == 204
    assert store.work_once()
    assert submit(c, report(addr, ALERT + b"4")) == 204
    assert messages(c)[0]["reason"] == "message_limit"


def test_import_budget_and_bad_ids(client, monkeypatch):
    c = client
    data = report(provision(c))
    data["candidates"].append(
        dict(
            data["candidates"][0],
            url="https://www.linkedin.com/jobs/view/234",
            title="Other",
        )
    )
    assert submit(c, data) == 204
    store.work_once()
    path = ROOT + "/messages/" + messages(c)[0]["id"]
    choices = [
        {"id": x["id"], "title": x["title"], "company": x["company"]}
        for x in c.get(path).json()["candidates"]
    ]
    assert (
        c.post(
            path + "/import",
            json={"candidates": [choices[0], dict(choices[1], id="0" * 32)]},
        ).status_code
        == 404
    )
    assert not storage.load_all_jobs("alice")
    monkeypatch.setenv("JSHQ_INBOX_IMPORTS", "1")
    result = c.post(path + "/import", json={"candidates": choices}).json()
    assert (result["imported"], result["review"], result["reason"]) == (
        1,
        1,
        "import_limit",
    )
    c.post(path + "/junk")
    assert not c.get(path).json()["candidates"]
    assert len(storage.load_all_jobs("alice")) == 1


def test_dead_letter_then_retry(client, monkeypatch):
    import inbox_import

    c = client
    data = report(provision(c))
    c.post(ROOT + "/settings", json={"auto_import": True})
    assert submit(c, data) == 204
    t = store.now()

    def failure(*args):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(inbox_import, "import_candidate", failure)
        for i in range(3):
            patch.setattr(store, "now", lambda: t + i * 180)
            assert store.work_once()
            assert not store.work_once()
    (failed,) = messages(c)
    assert failed["state"] == "failed"
    path = ROOT + "/messages/" + failed["id"]
    assert c.post(path + "/retry").is_success
    assert store.work_once()
    assert messages(c)[0]["state"] == "review"
    assert c.post(path + "/retry").status_code == 409


def test_expired_confirmation_and_revocation(client, monkeypatch):
    c = client
    addr = provision(c)
    c.post(ROOT + "/senders/remove", json={"email": SENDER})
    assert submit(c, report(addr)) == 204 and not messages(c)
    c.post(ROOT + "/senders/verify", json={"email": SENDER})
    with store.transaction() as db:
        nonce = db.execute("SELECT token FROM senders").fetchone()[0]
    t = store.now()
    monkeypatch.setattr(store, "now", lambda: t + 901)
    assert (
        c.post(
            ROOT + "/senders/confirm",
            json={"email": SENDER, "token": api.proof("alice", SENDER, nonce)},
        ).status_code
        == 400
    )


def test_automatic_import_and_replay_do_not_consume_ai_budget(client, monkeypatch):
    import ai_router
    import quotas

    def unexpected_call(*args, **kwargs):
        pytest.fail("Automatic inbox workflow attempted AI")

    monkeypatch.setattr(ai_router, "chat", unexpected_call)
    before = quotas.set_user_limits(
        "alice", daily_score_limit=1, daily_resume_limit=1, daily_cover_letter_limit=1
    )
    addr = provision(client)
    client.post(ROOT + "/settings", json={"auto_import": True})
    event = report(addr)
    assert submit(client, event) == 204
    assert store.work_once()
    assert messages(client)[0]["imported"] == 1
    assert submit(client, event) == 204
    assert not store.work_once()
    assert quotas.get_usage("alice") == before
    with store.transaction() as db:
        used = dict(db.execute("SELECT kind,sum(n) FROM counters WHERE uid='alice' GROUP BY kind"))
        assert (used["messages"], used["imports"], used["replay"]) == (1, 1, 1)
