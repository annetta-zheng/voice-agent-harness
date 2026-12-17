"""The edges a mutation run found unguarded: for each, one change to a comparison or a check left
every test green. Each test here pins one such edge from the outside, by what the caller is told
and what the rows say afterwards.

    who holds an item, and what the other caller hears
    an item that is gone, or was never read out
    the one-time code: expired, sent too often
    the registry: the fifth check and the sixth
    a number heard at exactly the confidence floor
    the counter-offer: equal, better, between, and a strategy that overshoots
    a hold that never left the building when the call ends
    mail that fails for the eighth time"""

from decimal import Decimal

import pytest

from chaos.lab import Lab
from chaos.run import Caller, invariants, live_lab, sales
from harness import faults, rounds, workers
from harness.faults import SimulatedCrash
from harness.rules import RulesError

from conftest import needs_db

LOAD = "DEMO-1001"          # posted 1850, limit 2050; the desk buys, so lower is better for it


def status(reply: dict) -> tuple:
    return reply["status"], reply["reason"]


def negotiation(lab) -> dict:
    return lab.rows("""select n.state, n.agreed_price, n.last_offer, n.quote_version
                        from negotiations n join items i on i.tenant_id = n.tenant_id and i.item_id = n.item_id
                       where n.tenant_id = {t} and i.external_ref = %s""", LOAD)[0]


def rounds_used(lab) -> list:
    return lab.rows("select round_no, counter, offer, decision from negotiation_rounds where tenant_id = {t} order by round_no")


# -- who holds an item ---------------------------------------------------------------------------------

def test_a_load_booked_on_one_call_is_taken_for_every_other_call(lab):
    first, second = sales(lab, "990001"), sales(lab, "990002")
    quoted = first.pitch()["quote_version"]
    second.pitch()                                             # both callers were read the same load
    assert status(first.book(LOAD, quoted)) == ("ok", "booked_dry_run")

    late = second.do("commit", {"load_id": LOAD})
    assert status(late) == ("rejected", "item_taken")
    assert "booked" not in (late["say"] or "").lower() and late["data"] == {}
    # One hold, and it is the first caller's. One confirmation, and it goes to the first caller.
    assert lab.rows("select call_id::text, state from holds where tenant_id = {t}") == [{"call_id": first.id, "state": "committed"}]
    assert lab.rows("select call_id::text from outbox where tenant_id = {t} and effect = 'booking_confirmation'") == [{"call_id": first.id}]
    assert lab.one("select count(*) from heard_values where tenant_id = {t} and call_id = %s and field = 'commit_terms'", second.id) == 0
    invariants(lab)


@needs_db
def test_an_item_that_is_gone_is_refused_without_asking_the_system_of_record_again():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        quoted = c.pitch()["quote_version"]
        lab.store.update("loads", LOAD, status="covered")      # somebody else took it, outside the engine
        assert status(c.book(LOAD, quoted)) == ("rejected", "item_gone")        # learned at the fresh read
        reads = lab.store.counters["read"]

        again = c.do("commit", {"load_id": LOAD})
        assert status(again) == ("rejected", "item_gone")     # no read-back is offered for a load that is gone
        assert lab.store.counters["read"] == reads and lab.store.counters["book"] == 0
        assert lab.rows("select state from holds where tenant_id = {t}") == [{"state": "released"}]
        assert lab.one("select status from items where tenant_id = {t} and external_ref = %s", LOAD) == "closed"
        invariants(lab)
    finally:
        lab.close()


def test_an_item_the_caller_was_never_read_cannot_be_priced_or_booked(lab):
    c = sales(lab)
    c.pitch()                                                  # DEMO-1001 is read out; DEMO-1007 matches too and is not
    assert lab.one("select count(*) from items where tenant_id = {t} and external_ref = 'DEMO-1007'") == 1
    for tool, args in (("commit", {"load_id": "DEMO-1007"}),
                       ("commit", {"load_id": "DEMO-1007", "caller_confirmation": "yes, book it"}),
                       ("evaluate_offer", {"load_id": "DEMO-1007", "amount": "eighteen hundred"})):
        assert status(c.do(tool, args)) == ("rejected", "unknown_item"), (tool, args)
    assert lab.one("select count(*) from holds where tenant_id = {t}") == 0
    assert lab.one("select count(*) from negotiations n join items i using (tenant_id, item_id) "
                   "where n.tenant_id = {t} and i.external_ref = 'DEMO-1007'") == 0
    invariants(lab)


def test_being_read_an_item_counts_for_the_call_it_happened_on(lab):
    """The standing offer belongs to the carrier and survives a hang-up. Having heard the load does not:
    on a new call it is read out again before it can be priced or booked."""
    first = sales(lab)
    first.pitch()
    agreed = first.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"})
    assert status(agreed) == ("ok", "agreed")
    lab.end(first.id)

    back = sales(lab)                                          # the same carrier calls back and skips the search
    for tool, args in (("commit", {"load_id": LOAD, "quote_version": agreed["quote_version"]}),
                       ("commit", {"load_id": LOAD, "caller_confirmation": "yes, book it"}),
                       ("evaluate_offer", {"load_id": LOAD, "amount": "seventeen hundred"})):
        assert status(back.do(tool, args)) == ("rejected", "unknown_item"), (tool, args)
    assert lab.one("select count(*) from holds where tenant_id = {t}") == 0
    assert negotiation(lab)["agreed_price"] == Decimal("1800.00")        # untouched by the refused calls
    # Once it is read out on this call, the agreement from the first call is still there to book.
    heard = back.pitch()
    assert heard["quote_version"] == agreed["quote_version"]
    assert status(back.book(LOAD, heard["quote_version"])) == ("ok", "booked_dry_run")
    assert lab.rows("select price from holds where tenant_id = {t}") == [{"price": Decimal("1800.00")}]
    invariants(lab)


# -- the one-time code ---------------------------------------------------------------------------------

def test_an_expired_code_does_not_verify_and_a_new_one_does(lab):
    c = Caller(lab, lab.call())
    assert status(c.do("verify_subject", {"identifier": "990001"})) == ("ok", "eligible")
    assert status(c.do("send_code")) == ("ok", "code_sent")
    right = " ".join(lab.last_code())
    lab.rows("update challenges set expires_at = now() - interval '1 second' where tenant_id = {t} returning 1")

    late = c.do("check_code", {"code": right})
    assert status(late) == ("rejected", "code_expired") and late["stage"] == "verify"
    assert lab.rows("select verified, stage, verified_at from calls where tenant_id = {t}") == \
        [{"verified": False, "stage": "verify", "verified_at": None}]
    assert lab.rows("select status, attempts from challenges where tenant_id = {t}") == [{"status": "expired", "attempts": 0}]
    assert status(c.do("find_items", {"origin": "Dallas", "destination": "Memphis"})) == ("rejected", "not_available_in_stage")
    # The old code is spent. Reading it again finds nothing waiting; a new code works.
    assert status(c.do("check_code", {"code": right})) == ("rejected", "no_code_pending")
    assert status(c.do("send_code")) == ("ok", "code_sent")
    assert status(c.do("check_code", {"code": " ".join(lab.last_code())})) == ("ok", "verified")
    invariants(lab)


@needs_db
def test_codes_are_counted_for_the_subject_across_calls():
    lab = Lab(settings={"code_max_sends": 2})
    try:
        answers = []
        for _ in range(3):                                     # three calls, the same carrier each time
            c = Caller(lab, lab.call())
            assert status(c.do("verify_subject", {"identifier": "990001"})) == ("ok", "eligible")
            answers.append(status(c.do("send_code")))
        assert answers == [("ok", "code_sent"), ("ok", "code_sent"), ("rejected", "rate_limited")]
        assert lab.one("select count(*) from challenges where tenant_id = {t}") == 2
        assert len([m for m in lab.store.messages() if m["key"].startswith("code:")]) == 2
        # Another carrier is not held back by this one's count.
        other = Caller(lab, lab.call())
        other.do("verify_subject", {"identifier": "990002"})
        assert status(other.do("send_code")) == ("ok", "code_sent")
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_call_gets_three_codes_and_then_a_person_even_without_a_rate_limit():
    def no_rate_limit(doc):
        doc["policies"] = [p for p in doc["policies"] if "rate_limit" not in p]

    lab = Lab(patch=no_rate_limit)
    try:
        c = Caller(lab, lab.call())
        c.do("verify_subject", {"identifier": "990001"})
        assert [status(c.do("send_code")) for _ in range(4)] == [("ok", "code_sent")] * 3 + [("handoff", "too_many_codes")]
        assert lab.one("select count(*) from challenges where tenant_id = {t}") == 3
        assert lab.rows("select kind, status from work_items where tenant_id = {t}") == [{"kind": "handoff", "status": "open"}]
        invariants(lab)
    finally:
        lab.close()


# -- the registry --------------------------------------------------------------------------------------

def test_five_registry_checks_are_answered_and_the_sixth_is_not(lab):
    c = Caller(lab, lab.call())
    seen = [status(c.do("verify_subject", {"identifier": f"12345{n}"})) for n in range(6)]
    assert seen == [("rejected", "not_eligible")] * 5 + [("rejected", "too_many_attempts")]
    assert lab.store.counters["registry"] == 5                 # the sixth never reached the registry
    assert lab.one("select count(*) from events where tenant_id = {t} and type = 'registry_checked'") == 5
    invariants(lab)


def test_the_fifth_registry_check_can_still_be_the_right_number(lab):
    c = Caller(lab, lab.call())
    for n in range(4):
        assert status(c.do("verify_subject", {"identifier": f"12345{n}"})) == ("rejected", "not_eligible")
    assert status(c.do("verify_subject", {"identifier": "990001"})) == ("ok", "eligible")


# -- what was heard ------------------------------------------------------------------------------------

@pytest.mark.parametrize("confidence,expected", [
    (0.59, ("needs_clarification", "low_confidence")),
    (0.60, ("ok", "agreed")),                                  # the floor itself is heard: "below" means below
    (None, ("ok", "agreed")),                                  # a platform that reports no confidence is not penalised
])
def test_a_number_is_read_at_the_confidence_floor_and_not_under_it(lab, confidence, expected):
    c = sales(lab)
    c.pitch()
    reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"}, confidence=confidence)
    assert status(reply) == expected
    assert negotiation(lab)["state"] == ("agreed" if expected[1] == "agreed" else "open")
    invariants(lab)


# -- the counter-offer ---------------------------------------------------------------------------------

@pytest.mark.parametrize("direction,theirs,ours,expected", [
    ("buy", 1850, 1850, True), ("buy", 1849, 1850, True), ("buy", 1851, 1850, False),
    ("sell", 200, 200, True), ("sell", 201, 200, True), ("sell", 199, 200, False),
])
def test_equal_is_good_enough_in_both_directions(direction, theirs, ours, expected):
    assert rounds.better_or_equal(direction, Decimal(theirs), Decimal(ours)) is expected


def test_a_counter_equal_to_the_standing_offer_is_agreed_and_uses_no_round(lab):
    c = sales(lab)
    c.pitch()
    reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen fifty"})
    assert status(reply) == ("ok", "agreed") and reply["data"]["agreed_price"] == Decimal("1850")
    assert rounds_used(lab) == []
    assert negotiation(lab)["agreed_price"] == Decimal("1850.00")
    invariants(lab)


def test_a_counter_better_than_the_standing_offer_is_agreed_at_the_counter(lab):
    c = sales(lab)
    c.pitch()
    reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "seventeen hundred"})
    assert status(reply) == ("ok", "agreed") and reply["data"]["agreed_price"] == Decimal("1700")
    assert "1,700" in reply["say"]
    now = negotiation(lab)
    assert now["agreed_price"] == Decimal("1700.00") and now["last_offer"] == Decimal("1850.00")
    assert rounds_used(lab) == []
    # The booking is at the caller's number, not at the posted one.
    assert status(c.book(LOAD, reply["quote_version"])) == ("ok", "booked_dry_run")
    assert lab.rows("select price from holds where tenant_id = {t}") == [{"price": Decimal("1700.00")}]
    invariants(lab)


def test_a_counter_inside_the_next_offer_is_agreed_at_the_counter_and_uses_one_round(lab):
    c = sales(lab)
    c.pitch()
    reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "nineteen hundred"})      # round one would offer 1920
    assert status(reply) == ("ok", "agreed") and reply["data"]["agreed_price"] == Decimal("1900")
    assert rounds_used(lab) == [{"round_no": 1, "counter": Decimal("1900.00"), "offer": None, "decision": "accept"}]
    assert negotiation(lab)["agreed_price"] == Decimal("1900.00")
    assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "nineteen hundred"})) == ("rejected", "already_agreed")
    assert len(rounds_used(lab)) == 1                          # saying it again uses nothing
    invariants(lab)


def past_the_limit(direction, posted, limit, round_no, max_rounds):
    """A strategy with a bug: it offers more than the limit allows."""
    return Decimal(str(limit)) + 500


def under_the_standing_offer(direction, posted, limit, round_no, max_rounds):
    """A strategy with the other bug: it walks back from what was already offered."""
    return Decimal(str(posted)) - 500


def with_strategy(name: str):
    def patch(doc):
        for p in doc["policies"]:
            if "bounded_rounds" in p:
                p["bounded_rounds"]["strategy"] = {"python": f"test_boundaries:{name}"}
    return patch


@needs_db
def test_a_strategy_that_overshoots_is_held_at_the_limit():
    lab = Lab(patch=with_strategy("past_the_limit"))
    try:
        c = sales(lab)
        c.pitch()
        reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty five hundred"})
        assert status(reply) == ("ok", "counter") and reply["data"]["offer"] == Decimal("2050")
        assert negotiation(lab)["last_offer"] == Decimal("2050.00")
        assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty four hundred"})) == ("ok", "counter")
        assert [r["offer"] for r in rounds_used(lab)] == [Decimal("2050.00")] * 2
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_strategy_that_walks_back_is_held_at_the_standing_offer():
    lab = Lab(patch=with_strategy("under_the_standing_offer"))
    try:
        c = sales(lab)
        c.pitch()
        reply = c.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty one hundred"})
        assert status(reply) == ("ok", "counter") and reply["data"]["offer"] == Decimal("1850")
        assert negotiation(lab)["last_offer"] == Decimal("1850.00")
        invariants(lab)
    finally:
        lab.close()


# -- policies stand without the stage that usually hides them ------------------------------------------

@needs_db
def test_a_stage_before_the_gate_cannot_offer_a_tool_that_touches_items():
    def open_the_stage(doc):
        doc["stages"]["verify"]["tools"].append("find_items")

    with pytest.raises(RulesError, match="find_items touches items and cannot be offered before the gate"):
        Lab(patch=open_the_stage)


@needs_db
def test_an_unverified_caller_is_refused_by_the_policy_even_if_the_stage_lists_the_tool():
    def open_the_stage(doc):
        doc["stages"]["verify"]["tools"].append("handoff")     # allowed by the stage, still behind `verified_before_loads`

    lab = Lab(patch=open_the_stage)
    try:
        c = Caller(lab, lab.call())
        reply = c.do("handoff", {"reason": "wants a rep"})
        assert status(reply) == ("rejected", "not_verified") and reply["data"] == {} and reply["say"]
        assert lab.one("select count(*) from work_items where tenant_id = {t}") == 0
        invariants(lab)
    finally:
        lab.close()


# -- the end of a call ---------------------------------------------------------------------------------

@needs_db
def test_a_hold_that_was_never_sent_is_released_when_the_call_ends():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        quoted = c.pitch()["quote_version"]
        faults.arm("F1")                                       # the process dies after the hold, before anything is sent
        with pytest.raises(SimulatedCrash):
            c.book(LOAD, quoted)
        faults.clear()
        assert lab.rows("select state, dispatches from holds where tenant_id = {t}") == [{"state": "held", "dispatches": 0}]

        assert lab.end(c.id) == {"status": "closed", "outcome": "no_deal", "had_system_failure": False}
        assert lab.rows("select state, release_reason from holds where tenant_id = {t}") == [{"state": "released", "release_reason": "never_sent"}]
        assert lab.store.counters["book"] == 0
        # The load is free again: the next caller can book it.
        nxt = sales(lab, "990002", source="live")
        assert status(nxt.book(LOAD, nxt.pitch()["quote_version"])) == ("ok", "booked")
        invariants(lab)
    finally:
        faults.clear()
        lab.close()


@needs_db
def test_a_call_with_a_booking_in_flight_does_not_close_until_it_is_settled():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        quoted = c.pitch()["quote_version"]
        faults.arm("F2")                                       # marked as dispatched, and then the process dies
        with pytest.raises(SimulatedCrash):
            c.book(LOAD, quoted)
        faults.clear()
        assert lab.end(c.id)["status"] == "deferred"
        assert lab.rows("select state, dispatches from holds where tenant_id = {t}") == [{"state": "held", "dispatches": 1}]
        assert lab.one("select ended_at from calls where tenant_id = {t} and call_id = %s", c.id) is None
    finally:
        faults.clear()
        lab.close()


# -- mail ----------------------------------------------------------------------------------------------

def test_mail_is_given_up_on_at_the_eighth_failure_and_not_at_the_seventh(lab):
    c = sales(lab)
    assert status(c.book(LOAD, c.pitch()["quote_version"])) == ("ok", "booked_dry_run")
    lab.store.inject("mailbox", "error", count=workers.MAX_DELIVERY_ATTEMPTS)

    def notice():
        return lab.rows("select status, attempts from outbox where tenant_id = {t} and effect = 'booking_confirmation'")[0]

    for attempt in range(1, workers.MAX_DELIVERY_ATTEMPTS):
        assert workers.deliver_outbox(lab.engine) == {"sent": 0, "failed": 1, "dead": 0}, attempt
        assert notice() == {"status": "pending", "attempts": attempt}
        lab.rows("update outbox set next_attempt_at = now() where tenant_id = {t} returning 1")
    assert notice()["attempts"] == 7 and lab.one("select count(*) from undelivered where tenant_id = {t}") == 0

    assert workers.deliver_outbox(lab.engine) == {"sent": 0, "failed": 0, "dead": 1}
    assert notice() == {"status": "dead", "attempts": 8}
    assert lab.one("select count(*) from undelivered where tenant_id = {t}") == 1
    assert lab.rows("select kind, required_role as role, status from work_items where tenant_id = {t}") == \
        [{"kind": "review", "role": "manager", "status": "open"}]
    invariants(lab)
