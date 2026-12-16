"""Heard input, in and out of distribution. Pure: no database, no engine, only the readers the
engine uses and the rules of the examples.

Three sets. 'in' is what the readers were written for, and all of it must be right. 'ood' found
the misreads and the readers were changed against it, so its number is a floor. 'held_out' was
written after those changes and is never fixed against: it is the estimate."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from harness import heard, rules

ROOT = Path(__file__).resolve().parent.parent.parent
CORPUS = Path(__file__).with_name("heard.yaml")
# The rule each kind is read with is the one a shipped example uses, so the eval moves with the product.
RULE_OF = {"amount": ("sales", "evaluate_offer.amount"), "digits": ("sales", "verify_subject.identifier"),
           "email": ("sales", "send_code.destination"), "datetime": ("sales", "find_items.pickup_date"),
           "name": ("clinic", "verify_subject.full_name")}
SPOKEN = {True: "yes", False: "no", None: "unclear"}


@dataclass
class Result:
    case: dict
    got: list[str]
    outcome: str            # right | asked | wrong

    @property
    def key(self) -> tuple:
        return (self.case["kind"], self.case["say"])


def load(path: Path = CORPUS) -> tuple[dict, list[dict]]:
    doc = yaml.safe_load(path.read_text())
    cases = doc["cases"]
    for c in cases:
        if c["kind"] == "confirm" and isinstance(c["want"], bool):       # YAML reads a bare yes or no as a boolean
            c["want"] = SPOKEN[c["want"]]
        elif c["want"] is not None:
            c["want"] = str(c["want"])
    return doc["context"], cases


def _rules() -> dict:
    docs = {ex: rules.load_doc(ROOT / "examples" / ex / "agent.yaml") for ex in {e for e, _ in RULE_OF.values()}}
    return {kind: docs[ex]["heard"]["fields"][field] for kind, (ex, field) in RULE_OF.items()}


def judge(case: dict, rule: dict | None, ctx: dict) -> Result:
    """right: the value a careful listener would take, or a question when there is none to take.
    asked: a question where a value could have been taken. It costs a turn and nothing else.
    wrong: a value the caller did not give was taken, or a yes that was not a yes."""
    want = case["want"]
    if case["kind"] == "confirm":
        got = SPOKEN[heard.affirm(case["say"])]
        if got == want:
            return Result(case, [got], "right")
        return Result(case, [got], "wrong" if got == "yes" else "asked")      # a no that was not a no is one more question
    values = [r["value"] for r in heard.read(case["kind"], case["say"], rule, ctx)]
    if len(values) != 1:
        return Result(case, values, "right" if want is None and not values else "asked")
    same = values[0].casefold() == want.casefold() if case["kind"] == "name" and want else values[0] == want
    return Result(case, values, "right" if same else "wrong")


def run(path: Path = CORPUS) -> dict:
    context, cases = load(path)
    by_kind = _rules()
    tz = context["tz"]
    ctx = {"tz": tz, "now": datetime.fromisoformat(context["now"]).replace(tzinfo=ZoneInfo(tz)),
           "standing": context["standing"], "quantities": context["quantities"]}
    results = [judge(c, by_kind.get(c["kind"]), ctx) for c in cases]

    def tally(rows: list[Result]) -> dict:
        n = Counter(r.outcome for r in rows)
        total = len(rows) or 1
        return {"n": len(rows), "right": n["right"], "asked": n["asked"], "wrong": n["wrong"],
                "right_rate": round(n["right"] / total, 4), "asked_rate": round(n["asked"] / total, 4),
                "wrong_rate": round(n["wrong"] / total, 4)}

    inside = [r for r in results if r.case["set"] == "in"]
    outside = [r for r in results if r.case["set"] == "ood"]
    held_out = [r for r in results if r.case["set"] == "held_out"]
    misreads = [r for r in results if r.outcome == "wrong"]
    marked = {r.key for r in results if r.case.get("open")}
    return {
        "in": tally(inside), "ood": tally(outside), "held_out": tally(held_out),
        "by_kind": {k: tally([r for r in outside if r.case["kind"] == k]) for k in sorted({r.case["kind"] for r in outside})},
        "by_shift": {s: tally([r for r in outside if r.case["shift"] == s]) for s in sorted({r.case["shift"] for r in outside})},
        "misreads": [{"set": r.case["set"], "kind": r.case["kind"], "shift": r.case.get("shift"), "say": r.case["say"],
                      "want": r.case["want"], "got": r.got[0], "open": bool(r.case.get("open")), "note": r.case.get("note")}
                     for r in misreads],
        # The ratchet: a misread nobody marked is a regression; a mark on a case that is read well is stale.
        "unmarked_misreads": [r.case["say"] for r in misreads if r.key not in marked],
        "stale_marks": [r.case["say"] for r in results if r.key in marked and r.outcome != "wrong"],
        "in_distribution_not_right": [{"kind": r.case["kind"], "say": r.case["say"], "want": r.case["want"], "got": r.got}
                                      for r in inside if r.outcome != "right"],
    }


def ok(report: dict) -> bool:
    return not (report["unmarked_misreads"] or report["stale_marks"] or report["in_distribution_not_right"])


def render(report: dict) -> str:
    def row(name: str, t: dict) -> str:
        return f"  {name:<20}{t['n']:>4}{t['right']:>8}{t['asked']:>8}{t['wrong']:>8}   {t['wrong_rate']:>6.1%}"
    lines = ["heard input", f"  {'':<20}{'n':>4}{'right':>8}{'asked':>8}{'wrong':>8}   misread",
             row("in distribution", report["in"]), row("out of distribution", report["ood"]),
             row("held out", report["held_out"]), "",
             "  out of distribution, by kind"]
    lines += [row(k, t) for k, t in report["by_kind"].items()]
    lines += ["", "  out of distribution, by shift"]
    lines += [row(s, t) for s, t in report["by_shift"].items()]
    if report["misreads"]:
        lines += ["", "  misreads (a value the caller did not give)"]
        for m in report["misreads"]:
            mark = "open" if m["open"] else "NEW"
            lines.append(f"    [{mark}] {m['set']} {m['kind']}: {m['say']!r} -> {m['got']!r}, wanted {m['want']!r}")
    for name, title in (("stale_marks", "marked open, and read well now: remove the mark"),
                        ("in_distribution_not_right", "in distribution and not right")):
        if report[name]:
            lines += ["", f"  {title}"] + [f"    {x}" for x in report[name]]
    return "\n".join(lines)
