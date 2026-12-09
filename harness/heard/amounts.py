"""Amounts spoken aloud. 'Two fifty' is 250 in total or 2.50 per unit: both readings are kept
when both are plausible for this item, and the caller is asked. A reading far outside what the
item could cost is dropped, so a misheard number is a question and never a low offer."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from .. import speak
from .numbers import candidates

TOTAL_HINT = re.compile(r"\b(total|flat|all[ -]in|all in)\b")


def _unit_hint(raw: str, unit: str) -> bool:
    noun = unit.removeprefix("per_")
    return bool(re.search(rf"(\b(a|an|per|each|every)\s+{noun}\b|/\s*{noun}\b)", raw.lower()))


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    """ctx: standing (the offer on the table, or None), quantities ({'per_mile': 452}), money unit."""
    nums = candidates(raw)
    units = [u for u in rule.get("units", ["total"]) if u != "total"]
    quantities = ctx.get("quantities") or {}
    hinted = [u for u in units if _unit_hint(raw, u)]
    plausible = rule.get("plausible", {})
    per_unit_below = Decimal(str(plausible.get("per_unit_below", 25)))
    found: list[tuple[Decimal, str, Decimal]] = []          # (total, unit, as said)
    for n in nums:
        said = Decimal(str(n))
        if hinted:
            for u in hinted:
                if quantities.get(u):
                    found.append((said * Decimal(str(quantities[u])), u, said))
        elif TOTAL_HINT.search(raw.lower()):
            found.append((said, "total", said))
        else:
            found.append((said, "total", said))
            for u in units:
                if quantities.get(u) and said < per_unit_below:
                    found.append((said * Decimal(str(quantities[u])), u, said))
    standing = ctx.get("standing")
    lo = Decimal(str(plausible.get("min_share_of_standing_offer", 0)))
    hi = Decimal(str(plausible.get("max_share_of_standing_offer", 3)))
    out: list[dict] = []
    seen: set[Decimal] = set()
    for total, unit, said in found:
        total = total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if total <= 0 or total in seen:
            continue
        if standing is not None and not (Decimal(str(standing)) * lo <= total <= Decimal(str(standing)) * hi):
            continue
        seen.add(total)
        if unit == "total":
            label = f"{speak.money(total)} total"
        else:
            noun = unit.removeprefix("per_")
            label = f"{speak.money(said)} a {noun}, which comes to {speak.money(total)}"
        out.append({"value": str(total), "unit": unit, "label": label})
    return out


def read_back(value: str, rule: dict) -> str:
    return speak.money(value)


def question(readings: list[dict], rule: dict) -> str:
    if len(readings) > 1:
        return "Just to be sure: is that " + ", or ".join(r["label"] for r in readings) + "?"
    return rule.get("ask") or "Sorry, I didn't catch that number. What rate are you looking for, in total dollars?"
