"""A booking the engine could not confirm ends in one of two ways: the system of record shows it,
or a person who looked says what happened. These tests cover the second way, the pause between
the reconciler's reads, and the notice that could not be delivered."""

import dataclasses
import uuid

import pytest

from chaos.run import invariants, live_lab, sales
from harness import commit, workers

from conftest import needs_db

LOAD = "DEMO-1001"


def status(reply: dict) -> tuple:
    return reply["status"], reply.get("reason")


def unknown_booking(lab, fault: str = "timeout"):
    """A live call whose booking request got no clear reply. `timeout`: it never arrived.
    `lost_reply`: it was booked and the reply was lost."""
    c = sales(lab, source="live")
    version = c.pitch()["quote_version"]
    lab.store.inject("book", fault)
    assert status(c.book(LOAD, version)) == ("handoff", "commit_unconfirmed")
    hold = lab.rows("select hold_id, state, checks, next_check_at from holds where tenant_id = {t}")[0]
    assert hold["state"] == "unknown"
    return c, str(hold["hold_id"])


def member(lab, role: str = "manager") -> str:
    return str(lab.one("select member_id from members where tenant_id = {t} and role = %s order by idp_subject limit 1", role))


def hold_row(lab) -> dict:
    return lab.rows("""select state, external_ref, release_reason, checks,
                              extract(epoch from next_check_at - now())::float as wait
                         from holds where tenant_id = {t}""")[0]


def work(lab, kind: str) -> list[dict]:
    return lab.rows("select status, required_role as role, owner_member_id, closed_reason, summary from work_items "
                    "where tenant_id = {t} and kind = %s", kind)


def events(lab, type_: str) -> list[dict]:
    return lab.rows("select payload, result, reason from events where tenant_id = {t} and type = %s order by seq", type_)


def confirmations(lab) -> list[dict]:
    workers.deliver_outbox(lab.engine)
    return [m for m in lab.store.messages() if m["key"].startswith("booking_confirmation")]


@pytest.fixture
def live():
    lab = live_lab()
    try:
        yield lab
    finally:
        lab.close()


# -- the reconciler asks again, further apart each time -------------------------------------------------

@needs_db
def test_a_read_that_settles_nothing_pushes_the_next_one_out(live):
    unknown_booking(live)
    reads = live.store.counters["read"]
    assert workers.reconcile(live.engine, 0, retry_after=60) == {"committed": 0, "unknown": 1, "skipped": 0}
    first = hold_row(live)
    assert first["checks"] == 1 and 55 < first["wait"] <= 60
    assert live.store.counters["read"] == reads + 1
    # Not due yet: the next pass does not touch the system of record at all.
    assert workers.reconcile(live.engine, 0, retry_after=60) == {"committed": 0, "unknown": 0, "skipped": 0}
    assert live.store.counters["read"] == reads + 1
    # Due: it asks again, and waits twice as long after.
    live.rows("update holds set next_check_at = now() - interval '1 second' where tenant_id = {t} returning 1")
    assert workers.reconcile(live.engine, 0, retry_after=60)["unknown"] == 1
    second = hold_row(live)
    assert second["checks"] == 2 and 115 < second["wait"] <= 120
    assert live.store.counters["book"] == 1          # it reads; it never sends again
    assert [w["status"] for w in work(live, "unknown_commit")] == ["open"]
    invariants(live)


@needs_db
def test_the_wait_between_reads_stops_growing_at_an_hour(live):
    unknown_booking(live)
    live.rows("update holds set checks = 12 where tenant_id = {t} returning 1")          # 60s * 2^12 is days
    workers.reconcile(live.engine, 0, retry_after=60)
    after = hold_row(live)
    assert after["checks"] == 13 and commit.RECHECK_CAP - 5 < after["wait"] <= commit.RECHECK_CAP


@needs_db
def test_a_record_that_does_not_answer_also_waits(live):
    unknown_booking(live)
    live.store.inject("read", "timeout", count=5)
    assert workers.reconcile(live.engine, 0, retry_after=60) == {"committed": 0, "unknown": 0, "skipped": 1}
    live.store.clear_faults()
    row = hold_row(live)
    assert (row["state"], row["checks"]) == ("unknown", 1) and row["wait"] > 55


@needs_db
def test_waiting_never_hides_a_booking_that_happened(live):
    c, hold_id = unknown_booking(live, "lost_reply")
    live.store.inject("read", "timeout", count=5)          # the first look learns nothing
    workers.reconcile(live.engine, 0, retry_after=60)
    live.store.clear_faults()
    assert hold_row(live)["state"] == "unknown"
    live.rows("update holds set next_check_at = now() - interval '1 second' where tenant_id = {t} returning 1")
    assert workers.reconcile(live.engine, 0, retry_after=60) == {"committed": 1, "unknown": 0, "skipped": 0}
    assert hold_row(live)["state"] == "committed"
    assert len(confirmations(live)) == 1
    invariants(live)


# -- a person says what happened ------------------------------------------------------------------------

@needs_db
def test_a_manager_says_it_was_booked(live):
    c, hold_id = unknown_booking(live)
    workers.reconcile(live.engine, 0, 0)
    manager = member(live)
    out = workers.resolve(live.engine, hold_id, "booked", "BK-7781", manager)
    assert out == {"hold_id": hold_id, "state": "committed", "booking_ref": "BK-7781", "release_reason": None}
    assert live.one("select status from items where tenant_id = {t} and external_ref = %s", LOAD) == "closed"
    item = work(live, "unknown_commit")
    assert [(w["status"], str(w["owner_member_id"]), w["closed_reason"]) for w in item] == [("closed", manager, "resolved: booked")]
    outcome = events(live, "commit_outcome")[-1]["payload"]
    assert (outcome["state"], outcome["booking_ref"], outcome["resolved_by"]) == ("committed", "BK-7781", manager)
    assert len(events(live, "work_item_closed")) == 1
    mails = confirmations(live)                      # the caller gets the confirmation the call could not send
    assert len(mails) == 1 and "BK-7781" in mails[0]["text"]
    assert live.store.counters["book"] == 1          # a person's answer sends nothing to the system of record
    assert workers.reconcile(live.engine, 0, 0) == {"committed": 0, "unknown": 0, "skipped": 0}
    invariants(live)


@needs_db
def test_a_manager_says_it_was_not_booked(live):
    c, hold_id = unknown_booking(live)
    workers.reconcile(live.engine, 0, 0)
    manager = member(live)
    out = workers.resolve(live.engine, hold_id, "not_booked", None, manager)
    assert (out["state"], out["release_reason"], out["booking_ref"]) == ("released", "resolved_by_person", None)
    assert live.one("select status from items where tenant_id = {t} and external_ref = %s", LOAD) == "open"
    assert [(w["status"], w["closed_reason"]) for w in work(live, "unknown_commit")] == [("closed", "resolved: not_booked")]
    released = events(live, "hold_released")[-1]["payload"]
    assert (released["reason"], released["resolved_by"]) == ("resolved_by_person", manager)
    assert confirmations(live) == []
    # The item is free again: the next caller is offered it and can book it.
    other = sales(live, "990002", "live")
    pitch = other.pitch()
    assert pitch["data"]["item"]["ref"] == LOAD
    assert status(other.book(LOAD, pitch["quote_version"])) == ("ok", "booked")
    assert live.store.counters["book"] == 2 and live.store.counters["book_applied"] == 1
    invariants(live)


@needs_db
@pytest.mark.parametrize("outcome, ref, who, reason", [
    ("booked", None, "manager", "missing_booking_ref"),
    ("booked", "   ", "manager", "missing_booking_ref"),
    ("not_booked", "BK-1", "manager", "unexpected_booking_ref"),
    ("maybe", None, "manager", "bad_outcome"),
    ("booked", "BK-1", "rep", "not_allowed"),
    ("booked", "BK-1", "nobody", "not_allowed"),
    ("booked", "BK-1", "not-a-uuid", "not_found"),
])
def test_an_answer_that_cannot_be_taken_changes_nothing(live, outcome, ref, who, reason):
    c, hold_id = unknown_booking(live)
    workers.reconcile(live.engine, 0, 0)
    by = {"manager": member(live), "rep": member(live, "rep"), "nobody": str(uuid.uuid4())}.get(who, who)
    journal = live.one("select count(*) from events where tenant_id = {t}")
    with pytest.raises(commit.NotResolvable) as refused:
        workers.resolve(live.engine, hold_id, outcome, ref, by)
    assert refused.value.reason == reason
    assert hold_row(live)["state"] == "unknown"
    assert [w["status"] for w in work(live, "unknown_commit")] == ["open"]
    assert live.one("select count(*) from events where tenant_id = {t}") == journal
    assert confirmations(live) == []


@needs_db
def test_a_manager_of_another_tenant_cannot_resolve_it(live):
    c, hold_id = unknown_booking(live)
    other = live_lab()
    try:
        with pytest.raises(commit.NotResolvable) as refused:
            workers.resolve(live.engine, hold_id, "booked", "BK-1", member(other))
        assert refused.value.reason == "not_allowed"
        with pytest.raises(commit.NotResolvable) as refused:      # nor reach this tenant's hold from the other engine
            workers.resolve(other.engine, hold_id, "booked", "BK-1", member(other))
        assert refused.value.reason == "not_found"
    finally:
        other.close()
    assert hold_row(live)["state"] == "unknown"


@needs_db
def test_only_an_unknown_hold_is_resolved_by_a_person(lab):
    c = sales(lab)
    version = c.pitch()["quote_version"]
    assert status(c.book(LOAD, version)) == ("ok", "booked_dry_run")
    hold_id = str(lab.one("select hold_id from holds where tenant_id = {t}"))
    for outcome, ref in (("not_booked", None), ("booked", "BK-1")):
        with pytest.raises(commit.NotResolvable) as refused:
            workers.resolve(lab.engine, hold_id, outcome, ref, member(lab))
        assert refused.value.reason == "not_unknown"
    assert lab.one("select state from holds where tenant_id = {t}") == "committed"
    with pytest.raises(commit.NotResolvable) as refused:
        workers.resolve(lab.engine, str(uuid.uuid4()), "booked", "BK-1", member(lab))
    assert refused.value.reason == "not_found"


@needs_db
def test_the_same_answer_twice_is_refused_the_second_time(live):
    c, hold_id = unknown_booking(live)
    manager = member(live)
    workers.resolve(live.engine, hold_id, "booked", "BK-7781", manager)
    with pytest.raises(commit.NotResolvable) as refused:
        workers.resolve(live.engine, hold_id, "not_booked", None, manager)
    assert refused.value.reason == "not_unknown"
    row = hold_row(live)
    assert (row["state"], row["external_ref"]) == ("committed", "BK-7781")
    assert len(confirmations(live)) == 1


@needs_db
def test_the_command_line_says_why_and_exits_non_zero(live, capsys):
    c, hold_id = unknown_booking(live)
    manager = member(live)
    assert workers._resolve_command(live.engine, [hold_id, "booked", "--by", manager]) == 1
    assert "missing_booking_ref" in capsys.readouterr().err
    assert workers._resolve_command(live.engine, [hold_id, "booked", "BK-7781"]) == 2          # nobody named: usage
    assert "usage" in capsys.readouterr().err
    assert hold_row(live)["state"] == "unknown"
    assert workers._resolve_command(live.engine, [hold_id, "booked", "BK-7781", "--by", manager]) == 0
    assert "committed" in capsys.readouterr().out
    assert hold_row(live)["state"] == "committed"


# -- a notice that will never arrive ----------------------------------------------------------------------

@needs_db
def test_a_notice_given_up_on_goes_to_a_manager():
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        version = c.pitch()["quote_version"]
        assert status(c.book(LOAD, version)) == ("ok", "booked")
        lab.engine.cfg = dataclasses.replace(lab.engine.cfg, recipient_allowlist=("nobody.example",))
        out = workers.deliver_outbox(lab.engine)
        assert out["dead"] == 1 and out["sent"] == 0
        assert lab.one("select count(*) from undelivered where tenant_id = {t}") == 1
        review = work(lab, "review")
        assert [(w["status"], w["role"]) for w in review] == [("open", "manager")]
        assert "could not be delivered" in review[0]["summary"]
        noted = events(lab, "notice_undelivered")
        assert len(noted) == 1 and noted[0]["result"] == "error" and noted[0]["reason"] == "recipient_not_allowed"
        assert workers.deliver_outbox(lab.engine) == {"sent": 0, "failed": 0, "dead": 0}      # told once, not every pass
        assert len(work(lab, "review")) == 1 and len(events(lab, "notice_undelivered")) == 1
        invariants(lab)
    finally:
        lab.close()
