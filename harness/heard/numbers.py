"""Spoken numbers. Returns every plausible reading of a phrase, never a best guess.

    "twenty four hundred"      -> [2400]
    "two thousand one hundred" -> [2100]
    "two fifty"                -> [250, 2.5]      a total, or dollars and cents
    "twenty one fifty"         -> [2150, 21.5]
    "two point one"            -> [2.1]
    "2,400" / "$2400" / "2.4k" -> [2400]
"""

from __future__ import annotations

import re

UNITS = {"zero": 0, "oh": 0, "o": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9}
TEENS = {"ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
         "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
        "eighty": 80, "ninety": 90}
SCALES = {"hundred": 100, "thousand": 1000, "grand": 1000, "k": 1000}
NUMERAL = re.compile(r"^\$?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(k)?$")


def tokens(text: str) -> list[str]:
    text = text.lower().replace("-", " ")
    return re.findall(r"\$?\d[\d,]*(?:\.\d+)?k?|[a-z]+", text)


def is_number_token(tok: str) -> bool:
    return tok in UNITS or tok in TEENS or tok in TENS or tok in SCALES or tok == "point" or bool(NUMERAL.match(tok))


def runs(toks: list[str]) -> list[tuple[int, int]]:
    """Every run of number tokens, as (start, end). 'and' sits inside a run only the way it is said
    inside one number: after a scale word and before a part below one hundred ('two thousand and
    fifty'). 'Between two thousand and twenty two hundred' is two numbers."""
    out: list[tuple[int, int]] = []
    start = None
    i = 0
    while i <= len(toks):
        tok = toks[i] if i < len(toks) else ""
        joins = False
        if tok == "and" and start is not None and toks[i - 1] in SCALES:
            j = i + 1
            while j < len(toks) and is_number_token(toks[j]):
                j += 1
            joins = j > i + 1 and not any(t in SCALES or NUMERAL.match(t) for t in toks[i + 1:j])
        if is_number_token(tok) or joins:
            start = i if start is None else start
        elif start is not None:
            out.append((start, i))
            start = None
        i += 1
    return out


def number_run(toks: list[str]) -> list[str]:
    """The longest run of number tokens (the first, when two are as long)."""
    best: list[str] = []
    for a, b in runs(toks):
        cur = [t for t in toks[a:b] if t != "and"]
        if len(cur) > len(best):
            best = cur
    return best


def _groups(words: list[str]) -> list[tuple[int, bool]] | None:
    """Split unit, teen and tens words into numbers below 100, the way they are said in pairs:
    'twenty one fifty' -> [21, 50]. The flag marks a group that began with 'oh' ('two oh five')."""
    out: list[tuple[int, bool]] = []
    i = 0
    while i < len(words):
        w = words[i]
        if w in TENS:
            v = TENS[w]
            if i + 1 < len(words) and words[i + 1] in UNITS and UNITS[words[i + 1]] > 0 and words[i + 1] not in ("oh", "o"):
                v += UNITS[words[i + 1]]
                i += 1
            out.append((v, False))
        elif w in TEENS:
            out.append((TEENS[w], False))
        elif w in ("oh", "o", "zero") and i + 1 < len(words) and words[i + 1] in UNITS:
            out.append((UNITS[words[i + 1]], True))
            i += 1
        elif w in UNITS:
            out.append((UNITS[w], False))
        elif w.isdigit() and int(w) < 100:
            out.append((int(w), False))
        else:
            return None
        i += 1
    return out


def _small(words: list[str]) -> int | None:
    """Standard reading of words with no 'thousand': 'three hundred twelve', 'twenty four hundred'."""
    total = 0
    cur = 0
    seen = False
    hundreds = 0
    for w in words:
        if w == "hundred":
            hundreds += 1
            if hundreds > 1:
                return None               # 'nineteen hundred hundred' is not a number
            cur = (cur or 1) * 100
            total += cur
            cur = 0
        else:
            g = _groups([w])
            if g is None:
                return None
            cur += g[0][0]
        seen = True
    return total + cur if seen else None


def _paired(words: list[str]) -> list[float]:
    """'two fifty' -> [250, 2.5]; 'twenty one fifty' -> [2150, 21.5]; 'two oh five' -> [205, 2.05]."""
    groups = _groups(words)
    if not groups:
        return []
    if len(groups) == 1:
        return [float(groups[0][0])]
    head = str(groups[0][0])
    tail = ""
    for value, oh in groups[1:]:
        tail += f"0{value}" if oh and value < 10 else str(value)
    out = [float(head + tail)]
    if len(tail) == 2:
        out.append(float(f"{head}.{tail}"))
    return out


def candidates(text: str) -> list[float]:
    run = number_run(tokens(text))
    if not run:
        return []
    # A plain numeral: 2400, 2,400, $2,400.50, 2.4k
    if len(run) == 1 and (m := NUMERAL.match(run[0])):
        value = float(m.group(1).replace(",", "") + (m.group(2) or ""))
        return [value * 1000 if m.group(3) else value]
    words: list[str] = []
    for tok in run:
        m = NUMERAL.match(tok)
        if m and not m.group(3) and not m.group(2):
            words.append(m.group(1).replace(",", ""))
        elif m:
            return []                     # a decimal numeral mixed with words: no reading
        else:
            words.append(tok)
    if "point" in words:
        i = words.index("point")
        whole = _small(words[:i]) if words[:i] else 0
        frac_groups = _groups(words[i + 1:])
        if whole is None or not frac_groups:
            return []
        frac = "".join(str(v) for v, _ in frac_groups)
        return [float(f"{whole}.{frac}")]
    # A leading numeral of three digits or more only stands alone ("2400 dollars").
    if words[0].isdigit() and int(words[0]) >= 100:
        return [float(words[0])] if len(words) == 1 else []
    scale_at = [i for i, w in enumerate(words) if w in ("thousand", "grand", "k")]
    if scale_at:
        i = scale_at[0]
        left = _small(words[:i]) if words[:i] else 1
        rest = words[i + 1:]
        if left is None:
            return []
        if not rest:
            return [float(left * 1000)]
        if "hundred" in rest:
            right = _small(rest)
            return [float(left * 1000 + right)] if right is not None else []
        paired = _paired(rest)
        return [float(left * 1000 + paired[0])] if paired else []
    if "hundred" in words:
        value = _small(words)
        return [float(value)] if value is not None else []
    return _paired(words)
