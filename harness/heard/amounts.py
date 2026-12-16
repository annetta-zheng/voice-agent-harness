"""Amounts spoken aloud. 'Two fifty' is 250 in total or 2.50 per unit: both readings are kept
when both are plausible for this item, and the caller is asked. A reading far outside what the
item could cost is dropped, so a misheard number is a question and never a low offer.

No reading at all, and so a question, when the words hold more than one number ('twenty one
fifty, no wait, twenty two fifty'), a number that moves another one ('fifty more'), a quantity in
place of a number ('a couple grand'), a hedge ('give or take'), a number the caller turned down
('I can't do nineteen hundred'), another currency, or a unit this item is not sold by."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from .. import speak
from .numbers import candidates, runs, tokens

VAGUE = re.compile(r"\b(couple|few|several)\b")
OTHER_CURRENCY = re.compile(r"(\b(euros?|pesos?|pounds?|quid|yen|yuan|rmb|rupees?|cad|canadian|bitcoin)\b|[€£¥₹])")
OTHER_UNIT = re.compile(r"\b(?:a|an|per|each|every)\s+(kilometers?|kilometres?|km|hour|day|night|week|month|pound|ton|pallet|stop|mile)\b")
HEDGE = re.compile(r"\b(give or take|or so|or thereabouts|ballpark|somewhere|ish)\b")
REFUSED = {"not", "cannot", "never", "can't", "won't", "couldn't", "wouldn't", "don't"}   # 'I can't do nineteen hundred'
MOVES_AFTER = {"more", "extra", "off", "less", "higher", "lower", "up", "down", "on"}     # 'fifty more', 'a thousand off', 'two hundred on top'
MOVES_BEFORE = {"add", "plus", "minus", "another", "knock", "bump", "raise", "drop"}
TOTAL_HINT = re.compile(r"\b(total|flat|all[ -]in|all in)\b")


def _unit_hint(raw: str, unit: str) -> bool:
    noun = unit.removeprefix("per_")
    return bool(re.search(rf"(\b(a|an|per|each|every)\s+{noun}\b|/\s*{noun}\b)", raw.lower()))


def _one_plain_number(raw: str, units: list[str]) -> bool:
    """One number, said as an amount of its own, in a currency and a unit this item has."""
    text = raw.lower()
    toks = tokens(text)
    found = runs(toks)
    if len(found) != 1 or VAGUE.search(text) or OTHER_CURRENCY.search(text) or HEDGE.search(text):
        return False
    known = {u.removeprefix("per_") for u in units}
    if any(m.rstrip("s") not in known and m not in known for m in OTHER_UNIT.findall(text)):
        return False
    a, b = found[0]
    lead = " ".join(toks[max(0, a - 5):a]).replace(" t ", "'t ").replace(" t", "'t") if a else ""
    if REFUSED & set(lead.split()):
        return False                      # a number the caller turned down is not the number they asked for
    after = toks[b] if b < len(toks) else ""
    before = [t for t in toks[max(0, a - 2):a] if t not in ("a", "an")]
    if after in MOVES_AFTER and not (after == "on" and (toks[b + 1] if b + 1 < len(toks) else "") != "top"):
        return False
    return not (before and before[-1] in MOVES_BEFORE)


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    """ctx: standing (the offer on the table, or None), quantities ({'per_mile': 452}), money unit."""
    units = [u for u in rule.get("units", ["total"]) if u != "total"]
    if not _one_plain_number(raw, units):
        return []
    nums = candidates(raw)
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
