"""The two state machines, each in one place: a hold and a negotiation.

Every statement that changes `holds.state` or `negotiations.state` is in this file (`move_hold`,
`move_deal`); the rest of the engine names a move and never writes a state. The database has the
same two tables as triggers (db/schema.sql: hold_moves, negotiation_moves), so a new state that
is added in one place and forgotten in the other fails a test, and a move this file would allow
by mistake still fails at the row.

    hold          held -> committed | unknown | released        unknown -> committed | released
                  committed and released are final: a hold is never revived, a new one is taken
    negotiation   open -> agreed | exhausted      exhausted -> agreed
                  agreed -> open | exhausted      an agreement taken back (items.reopen, items.rebase)

A hold that is held, sent or committed is *active*: it claims its item, and it binds the
agreement it was taken on. A released hold is history and binds nothing."""

from __future__ import annotations

from enum import StrEnum


class Hold(StrEnum):
    HELD = "held"
    COMMITTED = "committed"
    UNKNOWN = "unknown"
    RELEASED = "released"


class Deal(StrEnum):
    OPEN = "open"
    AGREED = "agreed"
    EXHAUSTED = "exhausted"


HOLD_START, DEAL_START = Hold.HELD, Deal.OPEN

HOLD_MOVES: dict[Hold, frozenset[Hold]] = {
    Hold.HELD: frozenset({Hold.COMMITTED, Hold.UNKNOWN, Hold.RELEASED}),
    Hold.UNKNOWN: frozenset({Hold.COMMITTED, Hold.RELEASED}),
    Hold.COMMITTED: frozenset(),
    Hold.RELEASED: frozenset(),
}

DEAL_MOVES: dict[Deal, frozenset[Deal]] = {
    Deal.OPEN: frozenset({Deal.AGREED, Deal.EXHAUSTED}),
    Deal.EXHAUSTED: frozenset({Deal.AGREED}),
    Deal.AGREED: frozenset({Deal.OPEN, Deal.EXHAUSTED}),
}

ACTIVE: tuple[str, ...] = tuple(s.value for s in Hold if s is not Hold.RELEASED)
UNSETTLED: tuple[str, ...] = (Hold.HELD.value, Hold.UNKNOWN.value)      # sent or not, no outcome on record yet
HOLD_COLUMNS = frozenset({"external_ref", "release_reason"})
DEAL_COLUMNS = frozenset({"agreed_price", "last_offer", "last_counter", "limit_price", "call_id"})


class IllegalMove(Exception):
    """The code asked for a move the table does not have. A bug in the caller, never a caller's input."""


def _sources(moves: dict, to, frm) -> list[str]:
    legal = [s for s, targets in moves.items() if to in targets]
    if frm is not None:
        asked = [type(to)(f) for f in frm]
        bad = [f.value for f in asked if f not in legal]
        if bad:
            raise IllegalMove(f"{type(to).__name__.lower()}: {', '.join(bad)} -> {to.value} is not a move")
        legal = asked
    if not legal:
        raise IllegalMove(f"{type(to).__name__.lower()}: nothing moves to {to.value}")
    return [s.value for s in legal]


def move_hold(conn, tenant_id, hold_id, to: Hold, *, frm=None, sent: bool | None = None, **cols) -> bool:
    """Move one hold. True when this statement moved it; False when it was not in a state the move
    starts from (somebody settled it first), which callers treat as "nothing left to do".

    frm    narrow the states the move may start from; must be a subset of the table's
    sent   only a hold that was (True) or was not (False) sent to the system of record"""
    to = Hold(to)
    unknown = set(cols) - HOLD_COLUMNS
    if unknown:
        raise IllegalMove(f"hold: {sorted(unknown)} is not set by a move")
    sets = "".join(f", {c} = %s" for c in cols)
    cond, params = "", [to.value, *cols.values(), tenant_id, hold_id, _sources(HOLD_MOVES, to, frm)]
    if sent is not None:
        cond, params = " and dispatches = %s", [*params, 1 if sent else 0]
    return conn.execute(f"update holds set state = %s{sets}, updated_at = now() "
                        f"where tenant_id = %s and hold_id = %s and state = any(%s){cond}", params).rowcount == 1


def move_deal(conn, tenant_id, negotiation_id, to: Deal | None = None, *, frm=None, bump: bool = False,
              expect: dict | None = None, **cols) -> dict | None:
    """Change one negotiation, and return the row as it is now, or None when it was not in a state
    the move starts from or `expect` (column = value) no longer holds.

    to      the new state; None keeps the state (a counter-offer inside a round, a new limit)
    bump    quote_version + 1: the number on the table changed, a yes to the old one books nothing"""
    unknown = (set(cols) | set(expect or {})) - DEAL_COLUMNS - {"quote_version"}
    if unknown or "quote_version" in cols:
        raise IllegalMove(f"negotiation: {sorted(unknown) or ['quote_version']} is not set by a move")
    sets, params = [f"{c} = %s" for c in cols], list(cols.values())
    if to is not None:
        to = Deal(to)
        sets.append("state = %s")
        params.append(to.value)
    if bump:
        sets.append("quote_version = quote_version + 1")
    where, tail = "tenant_id = %s and negotiation_id = %s", [tenant_id, negotiation_id]
    if to is not None:
        where, tail = where + " and state = any(%s)", [*tail, _sources(DEAL_MOVES, to, frm)]
    elif frm is not None:
        where, tail = where + " and state = any(%s)", [*tail, [Deal(f).value for f in frm]]
    for col, value in (expect or {}).items():
        where, tail = where + f" and {col} = %s", [*tail, value]
    return conn.execute(f"update negotiations set {', '.join(sets)}, updated_at = now() where {where} returning *",
                        [*params, *tail]).fetchone()


def after_take_back(rounds_used: int, max_rounds: int) -> Deal:
    """Where an agreement goes when it is taken back: no round is given back, so with the rounds
    used up the final offer stands again."""
    return Deal.EXHAUSTED if rounds_used >= max_rounds else Deal.OPEN
