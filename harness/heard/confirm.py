"""The caller's answer to a read-back. Yes, no, or unclear: unclear is never taken as yes."""

from __future__ import annotations

import re

NO = [r"\bno\b", r"\bnope\b", r"\bnah\b", r"\bwrong\b", r"\bincorrect\b", r"\bnot (right|correct|it)\b",
      r"\bwait\b", r"\bhold on\b", r"\bdon'?t\b", r"\bdo not\b", r"\bcancel\b", r"\bactually\b"]
YES = [r"\byes\b", r"\byeah\b", r"\byep\b", r"\byup\b", r"\bcorrect\b", r"\bright\b", r"\bsure\b",
       r"\bok(ay)?\b", r"\baffirmative\b", r"\bsounds good\b", r"\bgo ahead\b", r"\bbook it\b",
       r"\bdo it\b", r"\bplease do\b", r"\bconfirmed?\b", r"\bperfect\b", r"\bthat works\b", r"\bdeal\b"]


def affirm(words: str | None) -> bool | None:
    if not words or not words.strip():
        return None
    text = words.lower()
    if any(re.search(p, text) for p in NO):
        return False
    if any(re.search(p, text) for p in YES):
        return True
    return None
