"""Spoken forms. The engine writes numbers, times and addresses the way they should be said,
so the model never has to re-phrase a value (a number the model re-phrases is a number it can
change)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

DIGIT_WORDS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

# Zone names people say on the phone. Anything else falls back to the zone's own abbreviation.
ZONE_NAMES = {
    "America/New_York": "Eastern", "America/Detroit": "Eastern", "America/Chicago": "Central",
    "America/Denver": "Mountain", "America/Phoenix": "Arizona", "America/Boise": "Mountain",
    "America/Los_Angeles": "Pacific", "America/Anchorage": "Alaska", "Pacific/Honolulu": "Hawaii",
    "UTC": "UTC", "Europe/London": "UK", "Europe/Madrid": "Central European",
}
COMMON_DOMAIN_WORDS = {"gmail", "yahoo", "outlook", "hotmail", "icloud", "aol", "proton", "example",
                       "com", "net", "org", "edu", "gov", "io", "co"}


def digits(value: str) -> str:
    """'990001' -> 'nine, nine, zero, zero, zero, one'. Letters are said as letters."""
    out = []
    for ch in str(value):
        if ch.isdigit():
            out.append(DIGIT_WORDS[int(ch)])
        elif ch.isalpha():
            out.append(ch.upper())
        elif ch == "-":
            out.append("dash")
    return ", ".join(out)


def spell(text: str) -> str:
    """'jay' -> 'J, A, Y'. Digits are said as digit words."""
    out = []
    for ch in text:
        if ch.isalpha():
            out.append(ch.upper())
        elif ch.isdigit():
            out.append(DIGIT_WORDS[int(ch)])
        elif ch == ".":
            out.append("dot")
        elif ch == "-":
            out.append("dash")
        elif ch == "_":
            out.append("underscore")
        elif ch == "+":
            out.append("plus")
        elif ch == " ":
            out.append("space")
        elif ch == "'":
            out.append("apostrophe")
    return ", ".join(out)


def money(amount, unit: str = "dollars") -> str:
    """2100 -> '2,100 dollars'. Whole units; cents only when there are any."""
    d = Decimal(str(amount))
    if d == d.to_integral_value():
        return f"{int(d):,} {unit}"
    return f"{d:,.2f} {unit}"


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def zone_name(tz: str, at: datetime | None = None) -> str:
    if tz in ZONE_NAMES:
        return ZONE_NAMES[tz]
    moment = (at or datetime.now(ZoneInfo(tz))).astimezone(ZoneInfo(tz))
    return moment.tzname() or tz


def day(d: date) -> str:
    """date(2030, 3, 4) -> 'Monday, March 4th'."""
    return f"{DAYS[d.weekday()]}, {MONTHS[d.month - 1]} {ordinal(d.day)}"


def clock(dt: datetime) -> str:
    hour = dt.hour % 12 or 12
    half = "AM" if dt.hour < 12 else "PM"
    return f"{hour} {half}" if dt.minute == 0 else f"{hour}:{dt.minute:02d} {half}"


def when(moment: datetime, tz: str) -> str:
    """A stored UTC instant, said in the zone of the place, with the zone's name:
    'Monday, March 4th at 8 AM Central'. '9 AM' on the phone means the caller's 9 AM unless
    the zone is said."""
    local = moment.astimezone(ZoneInfo(tz))
    return f"{day(local.date())} at {clock(local)} {zone_name(tz, local)}"


def email(address: str, spelled: bool = True) -> str:
    """Read an address back. The local part is always spelled; a domain label is spelled unless
    it is a word everybody knows."""
    local, _, domain = address.partition("@")
    parts = [spell(local) if spelled else local, "at"]
    labels = domain.split(".")
    said = []
    for label in labels:
        said.append(label if label in COMMON_DOMAIN_WORDS else spell(label))
    parts.append(" dot ".join(said))
    return ", ".join(parts[:2]) + ", " + parts[2]


def mask_email(address: str) -> str:
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}"
