"""Author: Codex. Compare the synthetic manifest to a local parser via its stdin contract."""

from collections import Counter
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def identity(card):
    return tuple(
        card[key] for key in ("title", "company", "url", "source", "description_kind")
    )


def measure(parser):
    fixtures = ROOT / "tests/fixtures/job_inbox/synthetic"
    cases = json.loads((fixtures / "expected.json").read_text(encoding="utf-8"))
    results = Counter(messages=len(cases))
    misses = []
    for name, expected in cases.items():
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(parser)],
            input=(fixtures / f"{name}.eml").read_bytes(),
            capture_output=True,
            check=True,
            timeout=10,
        )
        actual = json.loads(run.stdout)
        want = [identity(c) for c in expected["candidates"]]
        got = [identity(c) for c in actual["candidates"]]
        state_ok = actual["state"] == expected["state"]
        results["state_matches"] += state_ok
        results["expected_cards"] += len(want)
        results["returned_cards"] += len(got)
        results["exact_cards"] += sum((Counter(want) & Counter(got)).values())
        results["exact_messages"] += state_ok and want == got
        if not state_ok or want != got:
            misses.append(name)
    return dict(results, mismatches=misses)


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "inbox_parser.py"
    print(json.dumps(measure(path), indent=2))
