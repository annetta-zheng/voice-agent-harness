"""Dates and times spoken aloud. Every plausible reading is kept: "3/4" is March 4th or
April 3rd, "next Friday" is this coming Friday or the one after, "at nine" is 9 AM or 9 PM.
Relative words are resolved in a named zone, and the read-back says the zone's name."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .. import speak
from .numbers import TEENS, TENS, UNITS, candidates

MONTHS = {m.lower(): i + 1 for i, m in enumerate(speak.MONTHS)}
MONTHS.update({m[:3].lower(): i + 1 for i, m in enumerate(speak.MONTHS)})
MONTHS["sept"] = 9
WEEKDAYS = {d.lower(): i for i, d in enumerate(speak.DAYS)}
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
            "eighth": 8, "ninth": 9, "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13,
            "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17, "eighteenth": 18,
            "nineteenth": 19, "twentieth": 20, "thirtieth": 30}
for _tens, _base in (("twenty", 20), ("thirty", 30)):
    for _word, _n in list(ORDINALS.items()):
        if _n < 10:
            ORDINALS[f"{_tens} {_word}"] = _base + _n
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
SLASH = re.compile(r"\b(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?\b")
# Words that make a date a different date, or two: 'not tomorrow', 'friday or saturday', 'any day but friday'.
TAKEN_BACK = re.compile(r"\b(not|no|but|or|except|instead)\b")
# Words that move a day: 'a week from friday', 'two weeks from tomorrow'. No reading: the caller is asked for the date.
MOVED = re.compile(r"\b(from|weeks?|months?|days)\b")
DAY_OF_MONTH = re.compile(r"\bthe\s+(\d{1,2}|" + "|".join(sorted(ORDINALS, key=len, reverse=True)) + r")\b")
CLOCK = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?(?=\s|$|,)")


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year(text: str, past: bool, today: date) -> int | None:
    """A year in digits or words: '2030', 'nineteen eighty five', 'eighty five' (past dates only)."""
    for n in candidates(text):
        if n == int(n):
            n = int(n)
            if 1900 <= n <= 2100:
                return n
            if past and 0 <= n <= 99:
                century = today.year - today.year % 100
                return century + n if century + n <= today.year else century - 100 + n
    return None


def _dates(text: str, rule: dict, today: date) -> list[date]:
    past = bool(rule.get("past"))
    if TAKEN_BACK.search(text):
        return []
    if m := ISO.search(text):
        d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return [d] if d else []
    if m := SLASH.search(text):
        a, b = int(m.group(1)), int(m.group(2))
        year = None
        if m.group(3):
            year = int(m.group(3))
            if year < 100:
                year = _year(str(year), True, today) if past else 2000 + year
        elif past:
            return []                     # a past date with no year is not a date
        orders = [(a, b)] if rule.get("numeric_order") == "mdy" else [(a, b), (b, a)]
        if rule.get("numeric_order") == "dmy":
            orders = [(b, a)]
        out = []
        for month, day_ in orders:
            d = _safe_date(year or today.year, month, day_)
            if d and year is None and d < today:
                d = _safe_date(today.year + 1, month, day_)
            if d and d not in out:
                out.append(d)
        return out
    words = re.findall(r"[a-z]+|\d+", re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text))
    month_at = next((i for i, w in enumerate(words) if w in MONTHS), None)
    if month_at is not None:
        month = MONTHS[words[month_at]]
        rest = words[:month_at] + ["|"] + words[month_at + 1:]
        joined = " ".join(rest)
        day_ = None
        for phrase in sorted(ORDINALS, key=len, reverse=True):
            if re.search(rf"\b{phrase}\b", joined):
                day_ = ORDINALS[phrase]
                joined = re.sub(rf"\b{phrase}\b", " ", joined, count=1)
                break
        if day_ is None:
            after = joined.split("|")[1].split()
            before = joined.split("|")[0].split()
            for seq in (after, before):
                for i, w in enumerate(seq):
                    n = None
                    if w.isdigit() and 1 <= int(w) <= 31:
                        n = int(w)
                    elif w in TENS and TENS[w] <= 30:
                        n = TENS[w]
                        if i + 1 < len(seq) and seq[i + 1] in UNITS and UNITS[seq[i + 1]]:
                            n += UNITS[seq[i + 1]]
                            seq[i + 1] = " "
                    elif w in TEENS:
                        n = TEENS[w]
                    elif w in UNITS and UNITS[w]:
                        n = UNITS[w]
                    if n:
                        day_ = n
                        seq[i] = " "
                        break
                if day_:
                    joined = " ".join(before) + " | " + " ".join(after)
                    break
        if day_ is None:
            return []
        year = _year(joined.replace("|", " "), past, today)
        if year is None and past:
            return []
        d = _safe_date(year or today.year, month, day_)
        if d and year is None and d < today:
            d = _safe_date(today.year + 1, month, day_)
        return [d] if d else []
    if past or MOVED.search(text):
        return []
    found: list[list[date]] = []
    if re.search(r"\bday after tomorrow\b", text):
        found.append([today + timedelta(days=2)])
    elif re.search(r"\btomorrow\b", text):
        found.append([today + timedelta(days=1)])
    if re.search(r"\b(today|tonight|this (morning|afternoon|evening))\b", text):
        found.append([today])
    for name, idx in WEEKDAYS.items():
        if re.search(rf"\b{name}\b", text):
            ahead = (idx - today.weekday()) % 7 or 7
            first = today + timedelta(days=ahead)
            if re.search(rf"\bnext\s+{name}\b", text) and ahead < 7:
                found.append([first, first + timedelta(days=7)])      # this coming one, or the one after
            else:
                found.append([first])
    if len(found) != 1:
        return []                         # no day, or two of them ('tomorrow, thursday'): ask
    out = found[0]
    if m := DAY_OF_MONTH.search(text):    # 'friday the fifteenth' must be a Friday and a fifteenth
        day_ = int(m.group(1)) if m.group(1).isdigit() else ORDINALS[m.group(1)]
        out = [d for d in out if d.day == day_]
    return out


def _times(text: str) -> list[time]:
    if re.search(r"\bnoon\b", text):
        return [time(12, 0)]
    if re.search(r"\bmidnight\b", text):
        return [time(0, 0)]
    hint = None
    if re.search(r"\b(a\.?m\.?|morning)\b", text):
        hint = "am"
    if re.search(r"\b(p\.?m\.?|afternoon|evening|tonight|night)\b", text):
        hint = "pm"
    hour = minute = None
    m = re.search(r"\b(?:at|around|by)\s+(.+)$", text) or re.search(r"(\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?))", text)
    if not m:
        return []
    tail = re.sub(r"\b(a\.?m\.?|p\.?m\.?|in the|morning|afternoon|evening|tonight|at night|o'?clock|sharp)\b", " ", m.group(1))
    if c := re.match(r"\s*(\d{1,2})(?::(\d{2}))?\s*$", tail):
        hour, minute = int(c.group(1)), int(c.group(2) or 0)
    else:
        nums = candidates(tail)
        for n in nums:
            if n == int(n) and 0 < n <= 12:
                hour, minute = int(n), 0
                break
            if n == int(n) and 100 <= n <= 1259 and int(n) % 100 < 60:
                hour, minute = int(n) // 100, int(n) % 100
                break
    if hour is None or hour > 23 or minute > 59:
        return []
    if hour > 12:
        return [time(hour, minute)]
    if hint == "am":
        return [time(hour % 12, minute)]
    if hint == "pm":
        return [time(hour % 12 + 12, minute)]
    return [time(hour % 12, minute), time(hour % 12 + 12, minute)]


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    """ctx: tz (IANA name), now (aware datetime, optional)."""
    tz = ctx.get("tz") or "UTC"
    now = (ctx.get("now") or datetime.now(ZoneInfo(tz))).astimezone(ZoneInfo(tz))
    text = raw.lower().strip()
    dates = _dates(text, rule, now.date())
    # A pickup is not in the past and a birth date is not in the future, whatever was heard.
    dates = [d for d in dates if (d <= now.date() if rule.get("past") else d >= now.date())]
    out = []
    if rule.get("part", "date") == "date":
        for d in dates:
            out.append({"value": d.isoformat(), "label": f"{speak.day(d)}, {d.year}" if rule.get("past") else speak.day(d)})
        return out
    times = _times(text)
    for d in dates:
        for t in times:
            local = datetime.combine(d, t, ZoneInfo(tz))
            out.append({"value": local.strftime("%Y-%m-%dT%H:%M"), "tz": tz, "label": speak.when(local, tz)})
    return out


def read_back(value: str, rule: dict, tz: str = "UTC") -> str:
    if "T" in value:
        return speak.when(datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(tz)), tz)
    d = date.fromisoformat(value)
    return f"{speak.day(d)}, {d.year}" if rule.get("past") else speak.day(d)


def question(readings: list[dict], rule: dict) -> str:
    if len(readings) > 1:
        return "Just to be sure: is that " + ", or ".join(r["label"] for r in readings) + "?"
    return rule.get("ask") or "Sorry, which date was that? You can give me the month and the day."
