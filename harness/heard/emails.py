"""Email addresses spoken aloud: 'jay at north haul dot example dot com' -> 'jay@northhaul.example.com'.
An address can be wrong by one letter and still sound right, so the read-back spells it."""

from __future__ import annotations

import re

from .. import speak
from .numbers import UNITS

ADDRESS = re.compile(r"^[a-z0-9][a-z0-9._+\-]*@[a-z0-9\-]+(\.[a-z0-9\-]+)+$")
WORDS = {"at": "@", "dot": ".", "period": ".", "point": ".", "underscore": "_", "dash": "-",
         "hyphen": "-", "minus": "-", "plus": "+"}
FILLER = {"uh", "um", "it's", "its", "my", "email", "is", "address", "the", "all", "one", "word",
          "lowercase", "that's", "thats"}
CORRECTION = {"no", "sorry", "wait", "actually", "mean", "instead", "scratch", "and", "or"}
MAX_WORDS_BEFORE_AT = 3          # 'prairie line dispatch' is a mailbox; a sentence is not


def read(raw: str, rule: dict, ctx: dict) -> list[dict]:
    text = raw.strip().lower()
    if not text.isascii():
        return []                         # 'josé' would lose a letter without a sound: ask for the spelling
    if "@" in text and not re.search(r"\s", text):
        return [{"value": text, "label": speak.email(text)}] if ADDRESS.match(text) else []
    toks = re.findall(r"[a-z0-9@._+\-]+", text)
    if CORRECTION & set(toks):
        return []                         # the caller took something back: start again from their spelling
    # 'j as in juliet': the letter was said, the word after 'as in' only names it.
    kept: list[str] = []
    i = 0
    while i < len(toks):
        if toks[i] == "as" and toks[i + 1:i + 2] == ["in"] and i + 2 < len(toks):
            if not kept or len(kept[-1]) != 1:
                return []
            i += 3
            continue
        kept.append(toks[i])
        i += 1
    toks = kept
    at = toks.index("at") if "at" in toks else len(toks)
    if len([t for t in toks[:at] if len(t) > 1 and t not in WORDS and t not in FILLER]) > MAX_WORDS_BEFORE_AT:
        return []
    # 'all one word' and friends are filler only before the '@'; after it every word is the domain.
    digits, words, spoken_number = "", "", False
    for i, tok in enumerate(toks):
        if tok in WORDS:
            digits, words = digits + WORDS[tok], words + WORDS[tok]
        elif tok in FILLER and "@" not in digits and not (tok == "one" and i > 0 and toks[i - 1] not in ("all",)):
            continue
        elif tok in UNITS and tok not in ("oh", "o"):
            # 'two rivers' is '2rivers' or 'tworivers': the ear cannot tell, so both stand and the caller is asked.
            digits, words, spoken_number = digits + str(UNITS[tok]), words + tok, True
        else:
            digits, words = digits + tok, words + tok
    found = []
    for out in ([digits, words] if spoken_number else [digits]):
        out = out.strip(".")
        if ADDRESS.match(out) and out not in [f["value"] for f in found]:
            found.append({"value": out, "label": speak.email(out, spelled=True)})
    return found


def read_back(value: str, rule: dict) -> str:
    return speak.email(value, spelled=rule.get("read_back", "spelled") == "spelled")


def question(readings: list[dict], rule: dict) -> str:
    if len(readings) > 1:
        return "I heard a number in that address. Is it written as a digit, or spelled out as a word?"
    return rule.get("ask") or "Sorry, I didn't get that address. Can you spell it for me?"
