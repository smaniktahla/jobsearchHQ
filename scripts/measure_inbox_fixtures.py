"""Author: Codex. Measure synthetic fixtures or a separate consented, redacted corpus."""

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def identity(card):
    return tuple(
        card[key] for key in ("title", "company", "url", "source", "description_kind")
    )


def measure(parser=None, *, held_out=None):
    fixtures = ROOT / "tests/fixtures/job_inbox/synthetic"
    if held_out is not None:
        if parser is not None:
            raise ValueError("Held-out evaluation uses only the isolated parser image")
        fixtures = Path(held_out).resolve()
        if fixtures.is_relative_to(ROOT) or (fixtures / "expected.json").is_symlink():
            raise ValueError(
                "Keep redacted fixtures and their manifest outside the checkout"
            )
        from transport.relay_service import RAW_LIMIT, run_parser

    cases = json.loads((fixtures / "expected.json").read_text(encoding="utf-8"))
    if not cases:
        raise ValueError("An empty manifest cannot measure accuracy")
    results = Counter(messages=len(cases))
    misses = []
    for name, expected in cases.items():
        if held_out is not None:
            if not re.fullmatch(r"case_[0-9]{3,6}", name):
                raise ValueError("Use opaque case IDs such as case_001")
            path = fixtures / f"{name}.eml"
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size > RAW_LIMIT
            ):
                raise ValueError(f"Invalid fixture {name}")
            actual = run_parser(path.read_bytes())
        else:
            run = subprocess.run(
                [sys.executable, "-I", "-B", str(parser or ROOT / "inbox_parser.py")],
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
    return dict(
        results, mismatches=misses, corpus="external" if held_out else "synthetic"
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("parser", nargs="?", type=Path)
    cli.add_argument(
        "--held-out",
        type=Path,
        help="Outside-repo directory of consented and redacted samples",
    )
    args = cli.parse_args()
    sys.path.insert(0, str(ROOT))
    print(json.dumps(measure(args.parser, held_out=args.held_out), indent=2))
