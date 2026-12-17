"""Author: Codex. Run the isolated synthetic pipeline using only a temporary data root."""

import os
import secrets
import sys
import tempfile
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory() as root:
        os.environ.update(
            JSHQ_DATA_DIR=root,
            JSHQ_INBOX_MODE="synthetic",
            JSHQ_INBOX_USERS="demo",
            JSHQ_INBOX_SECRET=secrets.token_hex(32),
        )
        import inbox_api as api
        import inbox_store as store
        import storage
        from models import User
        from scripts.inbox_fixture import fixture

        assert storage.DATA_DIR == Path(root)
        app = FastAPI()
        app.include_router(api.router)
        app.dependency_overrides[api.get_current_user] = lambda: User(id="demo")
        endpoint = "/api/job-inbox"
        email = "tester@example.test"
        with TestClient(app, headers={"X-Job-Inbox": "1"}) as c:

            def post(route, **kwargs):
                r = c.post(endpoint + route, json=kwargs)
                r.raise_for_status()
                return r.json()

            post("/enable")
            post("/senders/verify", email=email)
            post("/senders/confirm", email=email, token=fixture("demo", email, "code"))
            post("/settings", auto_import=True)
            for action in ["digest", "digest", "review", "junk", "blocked"]:
                fixture("demo", email, action)
            while store.work_once():
                pass
            rows = c.get(endpoint + "/messages").json()["messages"]
            assert sorted(row["state"] for row in rows) == [
                "blocked",
                "imported",
                "junk",
                "review",
            ]
            assert len(storage.load_all_jobs("demo")) == 2
            review = next(row["id"] for row in rows if row["state"] == "review")
            path = "/messages/" + review
            item = c.get(endpoint + path).json()["candidates"][0]
            post(
                path + "/import",
                candidates=[
                    {
                        "id": item["id"],
                        "title": item["title"],
                        "company": item["company"],
                    }
                ],
            )
            post("/messages/bulk-delete", ids=[row["id"] for row in rows])
            assert c.get(endpoint + "/messages").json()["total"] == 0
            assert len(storage.load_all_jobs("demo")) == 3
            print(
                "Passed: 5 sandbox deliveries, 4 receipts, 3 jobs retained after inbox deletion."
            )


if __name__ == "__main__":
    main()
