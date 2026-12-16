"""python -m evals.ood [--seed 7] [--episodes 60] [--steps 40] [--heard-only] [--json report.json]

Exits non-zero on a crash, a broken reply, a booking without a yes, a failed invariant, a misread
nobody marked, a mark that is no longer needed, or an in-distribution case that is not right."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import heard


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.ood", description="Out of distribution: heard input and the tool surface.")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--episodes", type=int, default=60, help="calls walked on the tool surface")
    ap.add_argument("--steps", type=int, default=40, help="tool calls per call")
    ap.add_argument("--heard-only", action="store_true", help="skip the tool surface (it needs PostgreSQL)")
    ap.add_argument("--json", metavar="FILE", help="write the full report here")
    a = ap.parse_args(argv)

    report = {"heard": heard.run()}
    print(heard.render(report["heard"]))
    good = heard.ok(report["heard"])
    if a.heard_only:
        pass
    elif not (os.environ.get("HARNESS_ADMIN_DSN") and os.environ.get("HARNESS_DSN")):
        print("\ntool surface\n  skipped: HARNESS_ADMIN_DSN and HARNESS_DSN are not set (`make ood` runs it in the stack)")
        good = False
    else:
        from . import scan                    # the lab needs a database; the heard part does not
        walked = scan.run(a.seed, a.episodes, a.steps)
        print("\n" + scan.render(walked))
        report["scan"] = walked.as_dict()
        good = good and walked.ok
    if a.json:
        with open(a.json, "w") as f:
            json.dump(report, f, indent=2, default=str)
    print("\nok" if good else "\nFAILED")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
