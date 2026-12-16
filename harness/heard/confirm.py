"""The caller's answer to a read-back. Yes, no, or unclear: unclear is never taken as yes.

A yes with a condition is not a yes ('yes, but change the price', 'sure, if you can do Thursday',
'book it for tomorrow instead'): it is a correction, and the read-back starts again. Neither is
a question ('is that right?'), a negated word ('that isn't right', 'I'm not sure'), or a yes
told in the third person ('the caller said yes'): a model that sums up in place of quoting is
asked for the caller's words."""

from __future__ import annotations

import re

NO = [r"\bno\b", r"\bnope\b", r"\bnah\b", r"\bwrong\b", r"\bincorrect\b", r"\bnot (right|correct|it)\b",
      r"\bwait\b", r"\bhold on\b", r"\bdon'?t\b", r"\bdo not\b", r"\bcancel\b", r"\bactually\b",
      r"n't\b", r"\b(isnt|doesnt|didnt|cant|wont|dont)\b", r"\bnot\b", r"\bbut\b", r"\bexcept\b", r"\binstead\b", r"\bunless\b", r"\bhowever\b",
      r"\bif\b", r"\bchange\b", r"\bthink about\b", r"\bmaybe\b"]
QUESTION = re.compile(r"\?|^\s*(is|are|was|did|does|do you|what|which|when|where|how|can you|could you|so)\b")
# The answer has to be the caller's own words. 'The caller said yes' is somebody's account of them.
REPORTED = re.compile(r"\b(caller|customer|user|system|assistant)\b|\b(he|she|they)\s+(said|says|confirmed|agreed)\b")
YES = [r"\byes\b", r"\byeah\b", r"\byep\b", r"\byup\b", r"\bcorrect\b", r"\bright\b", r"\bsure\b",
       r"\bok(ay)?\b", r"\baffirmative\b", r"\bsounds good\b", r"\bgo ahead\b", r"\bbook it\b",
       r"\bdo it\b", r"\bplease do\b", r"\bconfirmed?\b", r"\bperfect\b", r"\bthat works\b", r"\bdeal\b"]


def affirm(words: str | None) -> bool | None:
    if not words or not words.strip():
        return None
    text = words.lower()
    if any(re.search(p, text) for p in NO):
        return False
    if QUESTION.search(text):
        return None                       # the caller asked something back: that is not an answer
    if REPORTED.search(text):
        return None
    if any(re.search(p, text) for p in YES):
        return True
    return None
