"""Four rule bypasses a review reproduced, each kept as the test that reproduces it:

    a no after an accepted yes still booked
    a confirmation went out for a booking that did not happen, and twice for one that did
    an agreement had no exit, so a misheard number stuck to the pair
    two copies of one request with no id and no turn both ran"""

import threading
import time
from pathlib import Path

import pytest

from chaos.lab import Lab
from chaos.run import invariants, live_lab, sales
from harness import expr, faults, rules as rules_mod, workers
from harness.envelope import envelope

from conftest import needs_db

ROOT = Path(__file__).resolve().parent.parent
LOAD = "DEMO-1001"


def status(reply: dict) -> tuple:
    return reply["status"], reply["reason"]


def negotiation(lab) -> dict:
    """The negotiation on LOAD. A search discloses every match, so a call may hold others too."""
    return lab.rows("""select n.state, n.agreed_price, n.last_offer, n.quote_version
                        from negotiations n join items i on i.tenant_id = n.tenant_id and i.item_id = n.item_id
                       where n.tenant_id = {t} and i.external_ref = %s""", LOAD)[0]


def confirmations(lab) -> list[str]:
    workers.deliver_outbox(lab.engine)
    return [m["text"] for m in lab.store.messages() if not m["key"].startswith("code:")]


# -- a no after an accepted yes ------------------------------------------------------------------------

@needs_db
def test_a_no_after_an_accepted_yes_books_nothing():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
        assert status(c.do("commit", args)) == ("needs_confirmation", "read_back")
        lab.store.inject("read", "timeout", count=5)
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, book it"})) == ("failed", "record_unavailable")
        lab.store.clear_faults()
        no = c.do("commit", {**args, "caller_confirmation": "no, forget it, don't book it"})
        assert status(no) == ("ok", "not_confirmed")
        assert lab.store.counters["book"] == 0, "nothing was sent to the system of record"
        assert [h["state"] for h in lab.rows("select state from holds where tenant_id = {t}")] == ["released"]
        # The yes is withdrawn, not forgotten: the old row stays as evidence, and the next attempt reads the terms back again.
        heard = lab.rows("select status from heard_values where tenant_id = {t} and field = 'commit_terms' order by heard_id")
        assert [h["status"] for h in heard] == ["confirmed", "rejected"]
        args["quote_version"] = no["quote_version"]
        assert status(c.do("commit", {**args, "caller_confirmation": "yes"})) == ("needs_confirmation", "read_back")
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, go ahead"})) == ("ok", "booked")
        assert lab.store.counters["book_applied"] == 1
        invariants(lab)
    finally:
        lab.close()


@needs_db
def test_a_retry_after_a_failed_send_keeps_the_yes_and_costs_no_second_read_back():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
        c.do("commit", args)
        lab.store.inject("read", "timeout", count=5)
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, book it"})) == ("failed", "record_unavailable")
        lab.store.clear_faults()
        assert status(c.do("commit", {**args, "caller_confirmation": "yes, try again"})) == ("ok", "booked")
        assert lab.store.counters["book_applied"] == 1
        invariants(lab)
    finally:
        lab.close()


# -- the confirmation mail ---------------------------------------------------------------------------------

@needs_db
def test_a_no_at_the_read_back_sends_no_confirmation(lab):
    c = sales(lab)
    args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
    c.do("commit", args)
    assert status(c.do("commit", {**args, "caller_confirmation": "no, don't book it"})) == ("ok", "not_confirmed")
    assert lab.one("select count(*) from outbox where tenant_id = {t} and effect = 'booking_confirmation'") == 0
    assert confirmations(lab) == []
    invariants(lab)


@needs_db
def test_a_repeated_commit_after_a_booking_sends_one_confirmation(lab):
    c = sales(lab)
    version = c.pitch()["quote_version"]
    assert status(c.book(LOAD, version)) == ("ok", "booked_dry_run")
    again = c.do("commit", {"load_id": LOAD, "quote_version": version, "caller_confirmation": "yes, book it"})
    assert status(again) == ("ok", "booked_dry_run")
    assert lab.one("select count(*) from outbox where tenant_id = {t} and effect = 'booking_confirmation'") == 1
    assert len(confirmations(lab)) == 1
    invariants(lab)


@pytest.mark.parametrize("example", ["sales", "clinic", "hotel"])
def test_no_shipped_rules_file_confirms_a_booking_that_did_not_happen(example):
    rules = rules_mod.load(ROOT / "examples" / example / "agent.yaml")
    refused = envelope("ok", "not_confirmed", say="No problem, I haven't booked anything.")
    booked = envelope("ok", "booked", data={"booking_ref": "B-1", "terms": "the terms"})
    names = [n for n, ev in rules.doc["events"].items() if "{booking_ref}" in ev["notify"]["template"]]
    assert names, "the example has a confirmation event"
    for name in names:
        when = rules.doc["events"][name]["when"]
        assert not expr.truthy(when, {"tool": rules.commit_tool, "result": refused}), name
        assert expr.truthy(when, {"tool": rules.commit_tool, "result": booked}), name


@needs_db
def test_a_notice_whose_template_has_nothing_to_fill_it_is_not_sent_and_is_journaled():
    """A rules file can get `when` wrong. A mail with holes in it still must not go out, and must not vanish quietly."""
    def loose(doc):
        doc["events"]["booking_confirmed"]["when"] = "tool == 'commit' && result.status == 'ok'"
    lab = Lab(patch=loose)
    try:
        c = sales(lab)
        args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
        c.do("commit", args)
        c.do("commit", {**args, "caller_confirmation": "no"})
        assert lab.one("select count(*) from outbox where tenant_id = {t} and effect = 'booking_confirmation'") == 0
        skipped = lab.rows("select payload from events where tenant_id = {t} and type = 'outbox_skipped'")
        assert [s["payload"]["missing"] for s in skipped] == [["booking_ref", "terms"]]
        invariants(lab)
    finally:
        lab.close()


# -- an agreement nothing was booked on can be taken back ------------------------------------------------------

@needs_db
def test_a_no_at_the_read_back_reopens_a_misheard_agreement(lab):
    c = sales(lab)
    posted = c.pitch()["data"]["item"]["price"]
    heard_low = c.do("evaluate_offer", {"load_id": LOAD, "amount": "one thousand"})
    assert status(heard_low) == ("ok", "agreed") and heard_low["data"]["agreed_price"] == 1000
    back = c.do("commit", {"load_id": LOAD})
    assert status(back) == ("needs_confirmation", "read_back") and "1,000" in back["say"]
    no = c.do("commit", {"load_id": LOAD, "caller_confirmation": "no, that's wrong"})
    assert status(no) == ("ok", "not_confirmed")
    now = negotiation(lab)
    assert (now["state"], now["agreed_price"], now["last_offer"]) == ("open", None, posted)
    assert no["quote_version"] == now["quote_version"] == heard_low["quote_version"] + 1
    # The pair is not stuck: a new call hears the posted price again, and can book at it.
    again = sales(lab)
    p = again.pitch()
    assert p["data"]["item"]["price"] == posted
    assert status(again.book(LOAD, p["quote_version"])) == ("ok", "booked_dry_run")
    assert lab.one("select price from holds where tenant_id = {t}") == posted
    invariants(lab)


@needs_db
def test_a_corrected_number_replaces_an_agreement_and_the_same_number_does_not(lab):
    c = sales(lab)
    posted = c.pitch()["data"]["item"]["price"]
    assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "one thousand"})) == ("ok", "agreed")
    same = c.do("evaluate_offer", {"load_id": LOAD, "amount": "one thousand"})
    assert status(same) == ("rejected", "already_agreed") and same["data"]["agreed_price"] == 1000
    fixed = c.do("evaluate_offer", {"load_id": LOAD, "amount": "no, I said two thousand"})
    assert status(fixed) == ("ok", "counter") and fixed["data"]["offer"] > posted
    assert negotiation(lab)["state"] == "open"
    assert lab.one("select count(*) from negotiation_rounds where tenant_id = {t}") == 1
    invariants(lab)


@needs_db
def test_reopening_gives_back_no_rounds(lab):
    c = sales(lab)
    c.pitch()
    for _ in range(3):
        last = c.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty four hundred"})
    assert status(last) == ("ok", "final_offer")
    final = last["data"]["offer"]
    assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"})) == ("ok", "agreed")
    after = c.do("evaluate_offer", {"load_id": LOAD, "amount": "twenty four hundred"})
    assert status(after) == ("rejected", "final_offer_stands") and after["data"]["offer"] == final
    now = negotiation(lab)
    assert (now["state"], now["agreed_price"], now["last_offer"]) == ("exhausted", None, final)
    assert lab.one("select count(*) from negotiation_rounds where tenant_id = {t}") == 3
    invariants(lab)


@needs_db
def test_an_agreement_a_hold_rests_on_stays():
    """A hold that is held, sent or committed binds the price it was taken at. A released one binds
    nothing (tests/test_agreements_and_holds.py has the released, sent and committed cases)."""
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        c.pitch()
        agreed = c.do("evaluate_offer", {"load_id": LOAD, "amount": "eighteen hundred"})
        assert status(agreed) == ("ok", "agreed")
        args = {"load_id": LOAD, "quote_version": agreed["quote_version"]}
        c.do("commit", args)
        faults.arm("F1")                     # the hold is taken, then the process dies before anything is sent
        with pytest.raises(faults.SimulatedCrash):
            c.do("commit", {**args, "caller_confirmation": "yes"})
        faults.clear()
        assert [h["state"] for h in lab.rows("select state from holds where tenant_id = {t}")] == ["held"]
        assert status(c.do("evaluate_offer", {"load_id": LOAD, "amount": "two thousand"})) == ("rejected", "already_agreed")
        now = negotiation(lab)
        assert (now["state"], now["agreed_price"], now["quote_version"]) == ("agreed", 1800, agreed["quote_version"])
        invariants(lab)
    finally:
        faults.clear()
        lab.close()


@needs_db
def test_a_yes_on_one_line_while_the_other_line_takes_the_agreement_back_is_a_stale_quote(lab):
    """Same carrier on two lines. One says no to the read-back in the instant the other's yes is being written."""
    a, b = sales(lab), sales(lab)
    a.pitch()
    agreed = a.do("evaluate_offer", {"load_id": LOAD, "amount": "one thousand"})
    b.pitch()
    args = {"load_id": LOAD, "quote_version": agreed["quote_version"]}
    for line in (a, b):
        assert status(line.do("commit", args)) == ("needs_confirmation", "read_back")
    real, fired = lab.engine.cas, []

    def cas(conn, ctx):
        if ctx.call_id == b.id and ctx.words and not fired:      # b's checks passed; its hold is not written yet
            fired.append(status(a.do("commit", {**args, "caller_confirmation": "no, that's wrong"})))
        return real(conn, ctx)
    lab.engine.cas = cas
    try:
        yes = b.do("commit", {**args, "caller_confirmation": "yes, book it"})
    finally:
        lab.engine.cas = real
    assert fired == [("ok", "not_confirmed")]
    assert status(yes) == ("rejected", "stale_quote")
    assert lab.one("select count(*) from holds where tenant_id = {t}") == 0
    assert negotiation(lab)["state"] == "open"
    invariants(lab)


# -- two copies of one request, no id, no turn -------------------------------------------------------------

def twice_at_once(lab, call_id: str, tool: str, args: dict) -> list[dict]:
    """Both copies derive their key before either has written a row, a few milliseconds apart."""
    real, gate, seen, out = lab.engine._key, threading.Barrier(2), set(), []

    def key(conn, req, settings):
        me = threading.current_thread()
        first = me.name not in seen
        seen.add(me.name)
        if first and me.name == "late":
            time.sleep(0.01)
        derived = real(conn, req, settings)
        if first:
            gate.wait(timeout=10)
        return derived
    lab.engine._key = key
    try:
        ts = [threading.Thread(target=lambda: out.append(lab.tool(call_id, tool, args)), name=n) for n in ("early", "late")]
        [t.start() for t in ts]
        [t.join() for t in ts]
    finally:
        lab.engine._key = real
    return out


@needs_db
def test_two_copies_of_an_offer_without_an_id_or_a_turn_use_one_round(lab):
    c = sales(lab)
    c.pitch()
    one, two = twice_at_once(lab, c.id, "evaluate_offer", {"load_id": LOAD, "amount": "twenty four hundred"})
    assert status(one) == status(two) == ("ok", "counter") and one["data"] == two["data"]
    assert lab.one("select count(*) from negotiation_rounds where tenant_id = {t}") == 1
    assert lab.one("select count(*) from tool_invocations where tenant_id = {t} and tool = 'evaluate_offer'") == 1
    invariants(lab)


@needs_db
def test_two_copies_of_a_send_without_an_id_or_a_turn_send_one_code(lab):
    call = lab.call()
    assert lab.tool(call, "verify_subject", {"identifier": "990001"}, turn=1)["status"] == "ok"
    replies = twice_at_once(lab, call, "send_code", {})
    assert sorted(r["status"] for r in replies) in (["ok", "ok"], ["ok", "pending"]), replies
    assert len([m for m in lab.store.messages() if m["key"].startswith("code:")]) == 1
    assert lab.one("select count(*) from challenges where tenant_id = {t}") == 1
    invariants(lab)
