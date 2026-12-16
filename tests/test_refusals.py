"""Refusals the fixtures did not reach, found by reading what the coverage run left out: the
lockouts around the one-time code, a registry that does not answer, and mail that cannot be sent."""

from chaos.lab import Lab
from chaos.run import Caller, invariants, sales
from harness import workers


def status(reply: dict) -> tuple:
    return reply["status"], reply["reason"]


def test_wrong_codes_lock_the_call_and_then_the_subject(lab):
    c = Caller(lab, lab.call())
    assert status(c.do("verify_subject", {"identifier": "990001"})) == ("ok", "eligible")
    assert status(c.do("check_code", {"code": "one two three four five six"})) == ("rejected", "no_code_pending")
    assert status(c.do("send_code")) == ("ok", "code_sent")
    wrong = " ".join(str((int(d) + 1) % 10) for d in lab.last_code())
    first = c.do("check_code", {"code": wrong})
    assert status(first) == ("rejected", "wrong_code") and first["data"] == {"attempts_left": 2}
    c.do("check_code", {"code": wrong})
    assert status(c.do("check_code", {"code": wrong})) == ("rejected", "locked_out")
    # The right code is too late on this call, and a new call for the same subject gets no new code.
    assert status(c.do("check_code", {"code": " ".join(lab.last_code())})) == ("rejected", "locked_out")
    again = Caller(lab, lab.call())
    again.do("verify_subject", {"identifier": "990001"})
    assert status(again.do("send_code")) == ("rejected", "locked_out")
    assert lab.one("select count(*) from calls where tenant_id = {t} and verified") == 0
    invariants(lab)


def test_a_registry_that_does_not_answer_is_said_as_a_failure_and_guessing_numbers_stops(lab):
    c = Caller(lab, lab.call())
    lab.store.inject("registry", "error", count=1)
    assert status(c.do("verify_subject", {"identifier": "990001"})) == ("failed", "registry_unavailable")
    lab.store.clear_faults()
    seen = [status(c.do("verify_subject", {"identifier": f"12345{n}"})) for n in range(6)]
    assert ("rejected", "too_many_attempts") in seen and ("ok", "eligible") not in seen
    assert status(c.do("verify_subject", {"identifier": "990001"})) == ("rejected", "too_many_attempts")
    invariants(lab)


def test_a_subject_with_no_contact_on_file_is_asked_for_one(lab):
    c = Caller(lab, lab.call())
    assert status(c.do("verify_subject", {"identifier": "990004"})) == ("ok", "eligible")
    assert status(c.do("send_code")) == ("needs_clarification", "destination_needed")


def test_mail_that_cannot_be_delivered_is_retried_and_mail_to_a_stranger_is_dropped(lab):
    c = sales(lab)
    p = c.pitch()
    assert status(c.book("DEMO-1001", p["quote_version"])) == ("ok", "booked_dry_run")
    lab.store.inject("mailbox", "error", count=1)
    assert workers.deliver_outbox(lab.engine)["failed"] == 1
    assert lab.one("select status from outbox where tenant_id = {t} and effect = 'booking_confirmation'") == "pending"
    lab.rows("update outbox set next_attempt_at = now() where tenant_id = {t} returning 1")
    assert workers.deliver_outbox(lab.engine)["sent"] == 1

    # The caller's own address is allowed here and the sales desk is not: the notice is dropped, not sent.
    closed = Lab(allowlist=("@prairieline.example",))
    try:
        c = sales(closed)
        assert status(c.do("handoff", {"reason": "wants a person"})) == ("ok", "handoff_queued")
        before = len(closed.store.messages())
        assert workers.deliver_outbox(closed.engine)["dead"] == 1
        assert closed.one("select last_error from outbox where tenant_id = {t} and status = 'dead'") == "recipient_not_allowed"
        assert len(closed.store.messages()) == before
    finally:
        closed.close()
