"""Render fictional previews without sending mail. Author: Codex."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from transactional_email import render


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    pages = {
        "invite": "/accept-invite?token=fictional-preview",
        "welcome": "/",
        "password_reset": "/reset-password#token=fictional-preview",
        "password_changed": "/support",
        "google_recovery": "/google-recovery",
        "subscription_activated": "/billing",
        "payment_confirmed": "/billing",
        "payment_failed": "/billing",
        "plan_changed": "/billing",
        "subscription_cancelled": "/billing",
        "trial_expired": "/billing",
        "allowance_warning": "/billing",
        "allowance_exhausted": "/billing",
    }
    for kind, path in pages.items():
        message = render(kind, "https://jobs.example.test" + path, google=True)
        (args.output / f"{kind}.html").write_text(message.html, encoding="utf-8")
        (args.output / f"{kind}.txt").write_text(
            f"Subject: {message.subject}\n\n{message.text}\n", encoding="utf-8",
        )


if __name__ == "__main__":
    main()
