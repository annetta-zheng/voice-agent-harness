"""A person's name. One reading when it is only letters; the read-back spells it."""

from __future__ import annotations

import re

from .. import speak

NAME = re.compile(r"^[^\W\d_](?:[^\W\d_]|[' \-]){0,79}$")       # letters of any script
LEAD_IN = re.compile(r"^(my name is|my name's|the name is|the name's|name's|it's|it is|this is|i'm|i am)\s+")
TRAILER = re.compile(r"\s+(calling|speaking|here)$")
NOT_A_NAME = {"why", "what", "who", "how", "do", "does", "did", "you", "your", "need", "name", "is", "are", "the", "my",
              "i", "it", "this", "that", "not", "no", "yes", "please", "can", "could", "would", "don't", "same"}


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    text = re.sub(r"\s+", " ", raw.strip().lower())
    text = TRAILER.sub("", LEAD_IN.sub("", text))
    if not NAME.match(text) or NOT_A_NAME & set(text.split(" ")):
        return []
    value = " ".join(part.capitalize() for part in text.split(" "))
    return [{"value": value, "label": value}]


def read_back(value: str, rule: dict) -> str:
    if rule.get("read_back") == "spelled":
        return f"{value}, spelled " + "; ".join(speak.spell(part) for part in value.split(" "))
    return value


def question(readings: list[dict], rule: dict) -> str:
    return rule.get("ask") or "Sorry, could you say the name again, and spell the last name?"
