"""Digits spoken aloud: 'nine nine oh, double zero, one' -> '990001'.
Anything that is not a digit word or a known filler gives no reading at all."""

from __future__ import annotations

import re

from .. import speak
from .numbers import UNITS

FILLER = {"uh", "um", "er", "it's", "its", "it", "is", "my", "the", "number", "code", "mc", "dot",
          "id", "and", "that's", "thats", "that", "so", "okay", "ok", "dash", "then", "space"}
REPEAT = {"double": 2, "triple": 3}


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    toks = re.findall(r"[a-z']+|\d+", raw.lower())
    out = ""
    repeat = 1
    for tok in toks:
        if tok.isdigit():
            out += tok * repeat
        elif tok in UNITS:
            out += str(UNITS[tok]) * repeat
        elif tok in REPEAT:
            repeat = REPEAT[tok]
            continue
        elif tok in FILLER:
            continue
        else:
            return []                     # a stray word: no reading, ask again
        repeat = 1
    if repeat != 1 or not out:
        return []
    if not rule.get("min_length", 1) <= len(out) <= rule.get("max_length", 32):
        return []
    return [{"value": out, "label": speak.digits(out)}]


def read_back(value: str, rule: dict) -> str:
    return speak.digits(value)


def question(readings: list[dict], rule: dict) -> str:
    return rule.get("ask") or "Sorry, I didn't catch that number. Can you give it to me one digit at a time?"
