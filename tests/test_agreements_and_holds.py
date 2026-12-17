"""What an agreement is bound by, and what frees it.

    an active hold (held, sent, committed) binds the agreement it was taken on
    a released hold binds nothing: the agreement can be corrected or taken back again
    a limit that moved in the system of record moves the negotiation with it, so the pair is never stuck
    a yes covers the terms that were read out, not only the price: changed details need a new yes

and the two state machines behind it: the table in harness/lifecycle.py is the table in the database."""

import re
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from chaos.run import invariants, live_lab, sales
from harness import lifecycle
from harness.lifecycle import Deal, Hold
from mock.record import absolute

from conftest import needs_db

ROOT = Path(__file__).resolve().parent.parent
LOAD = "DEMO-1001"          # posted 1850, limit 2050; the desk buys, so lower is better for it


def status(reply: dict) -> tuple:
    return reply["status"], reply["reason"]


def negotiation(lab) -> dict:
    """The negotiation on LOAD. A search discloses every match, so a call may hold others too."""
    return lab.rows("""select n.state, n.agreed_price, n.last_offer, n.limit_price, n.quote_version
                        from negotiations n join items i on i.tenant_id = n.tenant_id and i.item_id = n.item_id
                       where n.tenant_id = {t} and i.external_ref = %s""", LOAD)[0]


def agreed_then_unsent(lab, amount: str = "eighteen hundred"):
    """An agreement, a yes, and a hold that was released before anything was sent."""
    c = sales(lab, source="live")
    c.pitch()
    agreed = c.do("evaluate_offer", {"load_id": LOAD, "amount": amount})
    assert status(agreed) == ("ok", "agreed")
    args = {"load_id": LOAD, "quote_version": agreed["quote_version"]}
    c.do("commit", args)
    lab.store.inject("read", "timeout", count=5)
    assert status(c.do("commit", {**args, "caller_confirmation": "yes"})) == ("failed", "record_unavailable")
    lab.store.clear_faults()
    assert lab.rows("select state, release_reason, price from holds where tenant_id = {t}") == \
        [{"state": "released", "release_reason": "never_sent", "price": Decimal("1800.00")}]
    return c, agreed, args


# -- a released hold binds nothing ---------------------------------------------------------------------

@needs_db
def test_an_agreement_whose_hold_was_released_can_be_corrected():
    lab = live_lab()
    try:
        c, agreed, _ = agreed_then_unsent(lab)
        fixed = c.do("evaluate_offer", {"load_id": LOAD, "amount": "no, I said nineteen fifty"})
        assert status(fixed) in (("ok", "counter"), ("ok", "agreed")), fixed
        now = negotiation(lab)
        assert now["agreed_price"] != 1800 and now["quote_version"] > agreed["quote_version"]
        # The released hold keeps what it was taken on: history is not rewritten.
        assert lab.rows("select state, price, quote_version from holds where tenant_id = {t}") == \
            [{"state": "released", "price": Decimal("1800.00"), "quote_version": agreed["quote_version"]}]
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_no_after_a_released_hold_takes_the_agreement_back():
    lab = live_lab()
    try:
        c, agreed, args = agreed_then_unsent(lab)
        no = c.do("commit", {**args, "caller_confirmation": "no wait, that's not right"})
        assert status(no) == ("ok", "not_confirmed")
        now = negotiation(lab)
        assert (now["state"], now["agreed_price"], now["last_offer"]) == ("open", None, 1850)
        assert no["quote_version"] == now["quote_version"] == agreed["quote_version"] + 1
        assert "1,850" in no["say"]
        # Not stuck: the standing offer can be booked.
        assert status(c.book(LOAD, no["quote_version"])) == ("ok", "booked")
        assert lab.store.counters["book_applied"] == 1
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_an_agreement_under_a_sent_hold_stays():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        c.pitch()
        agreed = c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"})
        lab.store.inject("book", "timeout")
        assert status(c.book(LOAD, agreed["quote_version"])) == ("handoff", "commit_unconfirmed")
        assert lab.one("select state from holds where tenant_id = {t}") == "unknown"
        assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "two thousand"})) == ("rejected", "already_agreed")
        now = negotiation(lab)
        assert (now["state"], now["agreed_price"], now["quote_version"]) == ("agreed", 1800, agreed["quote_version"])
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_an_agreement_under_a_committed_hold_stays(lab):
    c = sales(lab)
    c.pitch()
    agreed = c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"})
    assert status(c.book(LOAD, agreed["quote_version"])) == ("ok", "booked_dry_run")
    assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "two thousand"})) == ("rejected", "already_agreed")
    now = negotiation(lab)
    assert (now["state"], now["agreed_price"], now["quote_version"]) == ("agreed", 1800, agreed["quote_version"])
    invariants(lab)


# -- the limit moved in the system of record -----------------------------------------------------------

def haggle_to(c, amount: str) -> dict:
    """Ask for more than the standing offer until the desk gives a number at or above it."""
    r = c.do("evaluate_offer", {"load_id": LOAD, "amount": amount})
    while status(r) == ("ok", "counter"):
        r = c.do("evaluate_offer", {"load_id": LOAD, "amount": amount})
    return r


@needs_db
def test_a_limit_lowered_under_an_agreement_does_not_dead_end_the_pair():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        c.pitch()
        r = haggle_to(c, "nineteen eighty")
        assert status(r) == ("ok", "agreed") and r["data"]["agreed_price"] == 1980
        lab.store.update("loads", LOAD, max_rate=1900)
        changed = c.book(LOAD, r["quote_version"])
        assert status(changed) == ("rejected", "item_changed")
        now = negotiation(lab)
        assert now["agreed_price"] is None and now["state"] in ("open", "exhausted")
        assert now["limit_price"] == 1900 and now["last_offer"] <= 1900
        assert now["quote_version"] == r["quote_version"] + 1
        # The reply carries where the pair stands now, so the agent can say the current number.
        assert changed["quote_version"] == now["quote_version"]
        assert changed["data"]["item"]["price"] == now["last_offer"]
        assert "limit_price" not in str(changed) and "max_rate" not in str(changed)
        booked = c.book(LOAD, changed["quote_version"])
        assert status(booked) == ("ok", "booked") and booked["data"]["price"] == now["last_offer"]
        assert lab.store.counters["book_applied"] == 1
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_limit_lowered_between_calls_moves_the_standing_offer_at_the_next_pitch():
    lab = live_lab()
    try:
        first = sales(lab, source="live")
        first.pitch()
        r = first.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty four hundred"})
        assert status(r) == ("ok", "counter")
        offered = r["data"]["offer"]
        assert offered > 1850
        lab.store.update("loads", LOAD, max_rate=1860)
        lab.engine.flights.clear()
        again = sales(lab, source="live")
        p = again.pitch()
        assert p["data"]["item"]["price"] == 1860, "the closest number the desk can still stand behind"
        assert p["quote_version"] == r["quote_version"] + 1
        now = negotiation(lab)
        assert (now["limit_price"], now["last_offer"], now["state"]) == (1860, 1860, "open")
        assert status(again.book(LOAD, p["quote_version"])) == ("ok", "booked")
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_raised_limit_changes_no_number_the_caller_heard(lab):
    first = sales(lab)
    v = first.pitch()["quote_version"]
    lab.store.update("loads", LOAD, max_rate=2500)
    lab.engine.flights.clear()
    p = sales(lab).pitch()
    assert (p["data"]["item"]["price"], p["quote_version"]) == (1850, v)
    assert negotiation(lab)["limit_price"] == 2500
    invariants(lab)


@needs_db
def test_a_limit_moved_under_an_active_hold_leaves_the_agreement_alone(lab):
    c = sales(lab)
    c.pitch()
    r = haggle_to(c, "nineteen eighty")
    assert status(c.book(LOAD, r["quote_version"])) == ("ok", "booked_dry_run")
    lab.store.update("loads", LOAD, max_rate=1900)
    lab.engine.flights.clear()
    other = sales(lab)          # the same carrier calls again
    other.do("find_items", {"origin": "Dallas", "destination": "Memphis"})
    now = negotiation(lab)
    assert (now["state"], now["agreed_price"], now["limit_price"]) == ("agreed", 1980, 2050)
    invariants(lab)


# -- a yes covers the terms that were read out ---------------------------------------------------------

@needs_db
def test_details_that_changed_after_the_yes_need_a_new_yes():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        version = c.pitch()["quote_version"]
        args = {"load_id": LOAD, "quote_version": version}
        first = c.do("commit", args)
        assert status(first) == ("needs_confirmation", "read_back")
        lab.store.update("loads", LOAD, pickup_at=absolute("D+3T14:30"))
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, book it"})) == ("rejected", "item_changed")
        # Same reference, same price, same quote version: only the pickup moved. The earlier yes was to the old pickup.
        again = c.do("commit", {**args, "caller_confirmation": "yes"})
        assert status(again) == ("needs_confirmation", "read_back"), again
        assert again["say"] != first["say"] and "2:30" in again["say"]
        assert lab.store.counters["book"] == 0
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, that works"})) == ("ok", "booked")
        invariants(lab)
    finally:
        lab.close()


# -- the state machines: one table, in two places that cannot drift ------------------------------------

def schema_check(table: str) -> set[str]:
    """The values the schema's own check constraint on `state` allows."""
    text = (ROOT / "db" / "schema.sql").read_text()
    body = text[text.index(f"create table {table} ("):]
    listed = re.search(r"\n\s+state\s+text[^\n]*check \(state in \(([^)]*)\)\)", body).group(1)
    return set(re.findall(r"'(\w+)'", listed))


def test_the_states_in_the_code_are_the_states_in_the_schema():
    assert {s.value for s in Hold} == schema_check("holds")
    assert {s.value for s in Deal} == schema_check("negotiations")
    assert set(lifecycle.ACTIVE) == {"held", "committed", "unknown"}
    assert set(lifecycle.HOLD_MOVES) == set(Hold) and set(lifecycle.DEAL_MOVES) == set(Deal)


def test_no_module_but_lifecycle_writes_a_state():
    """A new move is added to the table, not written where it is needed."""
    # `state =` in the set list, not in the where clause: a filter on the state is not a write of it
    writes = re.compile(r"update\s+(holds|negotiations)\s+set\b(?:(?!\bwhere\b)[^;])*?\bstate\s*=", re.I | re.S)
    loose = re.compile(r"""['"]\s*(held|committed|unknown|released)['"]\s*,\s*['"](held|committed|unknown|released)""")
    offenders = []
    for path in sorted((ROOT / "harness").rglob("*.py")):
        if path.name == "lifecycle.py":
            continue
        text = path.read_text()
        if writes.search(text) or "update negotiations set" in text or "update holds set state" in text:
            offenders.append(f"{path.name}: writes a state")
        if loose.search(text) or "in ('held'" in text or "in ('open'" in text:
            offenders.append(f"{path.name}: its own list of states")
    assert offenders == []


def test_a_move_the_table_does_not_have_is_an_error_in_the_code_before_it_is_one_in_the_database():
    class NoDatabase:
        def execute(self, *a):
            raise AssertionError("no statement should be sent")
    with pytest.raises(lifecycle.IllegalMove):
        lifecycle.move_hold(NoDatabase(), "t", "h", Hold.HELD)
    with pytest.raises(lifecycle.IllegalMove):
        lifecycle.move_hold(NoDatabase(), "t", "h", Hold.RELEASED, frm=(Hold.COMMITTED,))
    with pytest.raises(lifecycle.IllegalMove):
        lifecycle.move_hold(NoDatabase(), "t", "h", Hold.RELEASED, state="held")
    with pytest.raises(lifecycle.IllegalMove):
        lifecycle.move_deal(NoDatabase(), "t", "n", Deal.OPEN, frm=(Deal.EXHAUSTED,))
    with pytest.raises(lifecycle.IllegalMove):
        lifecycle.move_deal(NoDatabase(), "t", "n", Deal.AGREED, quote_version=9)


def _tries(lab, statement: str, *params) -> bool:
    """Run one statement as the owner in a transaction that is always rolled back. True if the database took it."""
    from harness.db import admin
    with admin(lab.admin_dsn) as conn:
        try:
            conn.execute(statement, params)
            return True
        except psycopg.errors.RaiseException:
            return False
        finally:
            conn.rollback()


@needs_db
def test_the_database_allows_exactly_the_hold_moves_in_the_table(lab):
    c = sales(lab)
    assert status(c.book(LOAD, c.pitch()["quote_version"])) == ("ok", "booked_dry_run")
    hold = lab.one("select hold_id::text from holds where tenant_id = {t}")
    allowed = {}
    for frm in Hold:
        for to in Hold:
            if frm is to:
                continue
            # Put the row in `frm` with the trigger off, then try the move with it on. Only the trigger is under test,
            # so the other columns are set to whatever makes each state legal for the check constraints.
            shape = {"held": "dispatches = 0, dispatched_at = null, external_ref = null, release_reason = null",
                     "committed": "dispatches = 0, dispatched_at = null, external_ref = 'X', release_reason = null",
                     "unknown": "dispatches = 0, dispatched_at = null, external_ref = null, release_reason = null",
                     "released": "dispatches = 0, dispatched_at = null, external_ref = null, release_reason = 'never_sent'"}
            from harness.db import admin
            with admin(lab.admin_dsn) as conn:
                try:
                    conn.execute("alter table harness.holds disable trigger user")
                    conn.execute("alter table harness.holds drop constraint holds_unknown_means_sent")
                    conn.execute(f"update harness.holds set state = %s, {shape[frm.value]} where hold_id = %s", (frm.value, hold))
                    conn.execute("alter table harness.holds enable trigger user")
                    try:
                        conn.execute(f"update harness.holds set state = %s, {shape[to.value]} where hold_id = %s", (to.value, hold))
                        allowed[(frm, to)] = True
                    except psycopg.errors.RaiseException:
                        allowed[(frm, to)] = False
                finally:
                    conn.rollback()
    assert {pair for pair, ok in allowed.items() if ok} == {(f, t) for f, ts in lifecycle.HOLD_MOVES.items() for t in ts}
    assert not _tries(lab, "insert into harness.holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, "
                           "quote_version, terms_heard_id, state, external_ref) select tenant_id, item_id, item_direction, call_id, subject_id, "
                           "mode, negotiation_id, price, quote_version, terms_heard_id, 'committed', 'X' from harness.holds where hold_id = %s", hold)


@needs_db
def test_the_database_allows_exactly_the_negotiation_moves_in_the_table(lab):
    c = sales(lab)
    c.pitch()
    neg = lab.one("select negotiation_id::text from negotiations where tenant_id = {t}")
    shape = {"open": "agreed_price = null", "exhausted": "agreed_price = null", "agreed": "agreed_price = last_offer"}
    allowed = {}
    from harness.db import admin
    for frm in Deal:
        for to in Deal:
            if frm is to:
                continue
            with admin(lab.admin_dsn) as conn:
                try:
                    conn.execute("alter table harness.negotiations disable trigger user")
                    conn.execute(f"update harness.negotiations set state = %s, {shape[frm.value]} where negotiation_id = %s", (frm.value, neg))
                    conn.execute("alter table harness.negotiations enable trigger user")
                    try:
                        conn.execute(f"update harness.negotiations set state = %s, {shape[to.value]} where negotiation_id = %s", (to.value, neg))
                        allowed[(frm, to)] = True
                    except psycopg.errors.RaiseException:
                        allowed[(frm, to)] = False
                finally:
                    conn.rollback()
    assert {pair for pair, ok in allowed.items() if ok} == {(f, t) for f, ts in lifecycle.DEAL_MOVES.items() for t in ts}
    assert not _tries(lab, "insert into harness.negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price, last_offer, "
                           "agreed_price, state) select tenant_id, (select subject_id from harness.subjects s where s.tenant_id = n.tenant_id "
                           "and s.subject_id <> n.subject_id limit 1), item_id, call_id, direction, limit_price, last_offer, last_offer, 'agreed' "
                           "from harness.negotiations n where negotiation_id = %s", neg)
