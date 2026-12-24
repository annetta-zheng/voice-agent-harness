"""One reply shape for every tool, refusals included. The adapter always answers HTTP 200 with it:
a platform that retries or aborts on anything else must never see anything else, and a model that
learned the shape from one sample must find the same keys in every other."""

from __future__ import annotations

STATUSES = ("ok", "rejected", "needs_clarification", "needs_confirmation", "pending", "failed", "handoff")
# How a status is written in the journal.
RESULT = {"ok": "ok", "needs_clarification": "ok", "needs_confirmation": "ok", "pending": "ok",
          "rejected": "refused", "handoff": "refused", "failed": "error"}


def envelope(status: str, reason: str | None = None, say: str | None = None, ask: str | None = None,
             data: dict | None = None, next_actions: list[str] | None = None, stage: str | None = None,
             quote_version: int | None = None) -> dict:
    """say: a line the agent may speak as it is. ask: a question to put to the caller."""
    assert status in STATUSES, status
    return {"status": status, "reason": reason, "say": say, "ask": ask, "data": data or {},
            "next_actions": next_actions or [], "stage": stage, "quote_version": quote_version}


# Keys no reply, journal row or notice ever carries, whatever a rules file says: the database refuses a
# row that has one (db/schema.sql: *_hides_secrets). A rules file that asks to show one does not load
# (rules.RESERVED_KEYS), so nothing a domain meant to show is dropped here without a word.
ALWAYS_HIDDEN = frozenset({"code"})


def strip(value, hidden: frozenset):
    """Remove hidden keys anywhere in a reply. The agent's view is built without them in the first
    place; this is the second line, and the database's own check is the third."""
    if isinstance(value, dict):
        return {k: strip(v, hidden) for k, v in value.items() if k not in hidden and k not in ALWAYS_HIDDEN}
    if isinstance(value, list):
        return [strip(v, hidden) for v in value]
    return value
