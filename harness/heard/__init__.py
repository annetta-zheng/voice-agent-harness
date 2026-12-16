"""Heard input. Anything that came from speech is a claim: a reader returns every plausible
reading, the engine accepts a value only when exactly one is left, and for the fields that
matter it reads the value back and waits for the caller's yes."""

from __future__ import annotations

import unicodedata

from . import amounts, dates, digits, emails, names
from .confirm import affirm

READERS = {"digits": digits, "amount": amounts, "email": emails, "datetime": dates, "name": names}


def read(kind: str, raw: str, rule: dict, ctx: dict) -> list[dict]:
    if not isinstance(raw, str) or not raw.strip():
        return []
    # Full-width digits and the like are the same characters to a caller; the readers see one form.
    return READERS[kind].read(unicodedata.normalize("NFKC", raw), rule, ctx)


def read_back(kind: str, value: str, rule: dict, ctx: dict) -> str:
    if kind == "datetime":
        return dates.read_back(value, rule, ctx.get("tz") or "UTC")
    return READERS[kind].read_back(value, rule)


def question(kind: str, readings: list[dict], rule: dict) -> str:
    return READERS[kind].question(readings, rule)


__all__ = ["read", "read_back", "question", "affirm", "READERS"]
