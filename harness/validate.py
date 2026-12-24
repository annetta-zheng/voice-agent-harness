"""Check rules files:  python -m harness.validate examples/sales/agent.yaml ..."""

from __future__ import annotations

import sys
from pathlib import Path

from . import rules


def main(paths: list[str]) -> int:
    failed = 0
    for path in paths:
        found = rules.problems(rules.load_doc(path), Path(path).parent)
        if found:
            failed += 1
            print(f"{path}: {len(found)} problem(s)")
            for line in found:
                print(f"  {line}")
        else:
            doc = rules.load_doc(path)
            print(f"{path}: ok ({len(doc['tools'])} tools, {len(doc['stages'])} stages, {len(doc['policies'])} policies)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
