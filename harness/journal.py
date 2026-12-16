"""The journal of a call: what happened, in order, written in the same transaction as the change
it describes. Everything that writes (the gateway, the commit, the closeout, the workers) writes
through this, and nothing here knows any of them."""

from __future__ import annotations

import uuid
from decimal import Decimal

from .db import Jsonb
from .envelope import strip


class Journal:
    """Events of one transaction. They get their sequence numbers from the call's own counter,
    in the same transaction as the change they describe."""

    def __init__(self, engine, conn, call_id: str):
        self.engine, self.conn, self.call_id, self.rows = engine, conn, call_id, []

    def add(self, type_: str, *, item_id=None, tool=None, key=None, result=None, reason=None, duration_ms=None, payload=None):
        self.rows.append((type_, item_id, tool, key, result, reason, duration_ms, payload or {}))

    def flush(self) -> None:
        if not self.rows:
            return
        tenant = self.engine.tenant_id
        last = self.conn.execute("update calls set seq = seq + %s where tenant_id = %s and call_id = %s returning seq",
                                 (len(self.rows), tenant, self.call_id)).fetchone()["seq"]
        first = last - len(self.rows) + 1
        for i, (type_, item_id, tool, key, result, reason, duration_ms, payload) in enumerate(self.rows):
            self.conn.execute(
                """insert into events (tenant_id, call_id, seq, item_id, type, tool, invocation_key, result, reason, duration_ms, payload)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (tenant, self.call_id, first + i, item_id, type_, tool, key, result, reason, duration_ms,
                 Jsonb(strip(plain(payload), self.engine.rules.hidden_fields))))
        self.rows = []


def plain(value):
    """JSON-ready: decimals, dates and ids become numbers and strings."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def is_uuid(text: str) -> bool:
    try:
        uuid.UUID(str(text))
        return True
    except ValueError:
        return False
