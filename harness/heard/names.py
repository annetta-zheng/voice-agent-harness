"""A person's name. One reading when it is only letters; the read-back spells it."""

from __future__ import annotations

import re

from .. import speak

NAME = re.compile(r"^[a-z][a-z' \-]{0,79}$")


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    text = re.sub(r"\s+", " ", raw.strip().lower())
    if not NAME.match(text):
        return []
    value = " ".join(part.capitalize() for part in text.split(" "))
    return [{"value": value, "label": value}]


def read_back(value: str, rule: dict) -> str:
    if rule.get("read_back") == "spelled":
        return f"{value}, spelled " + "; ".join(speak.spell(part) for part in value.split(" "))
    return value


def question(readings: list[dict], rule: dict) -> str:
    return rule.get("ask") or "Sorry, could you say the name again, and spell the last name?"
