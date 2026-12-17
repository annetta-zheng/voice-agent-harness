"""A subject the registry knows and the tenant does not: there is no contact on file, so the caller
gives an address by voice. The address is read back before anything is sent, the challenge is
marked as the caller's own word, nothing goes on file, and a manager gets the address to vet.

Whether such a caller may book before a person has looked is the deployment's choice, made in the
rules file: the last two tests are the two answers."""

from chaos.lab import Lab
from chaos.run import Caller
from conftest import needs_db


def status(r):
    return r["status"], r["reason"]

NEW, KNOWN, LOAD = "990004", "990001", "DEMO-1001"
SPOKEN = "jay at northhaul dot example"


def new_subject(lab) -> Caller:
    c = Caller(lab, lab.call())
    assert status(c.do("verify_subject", {"identifier": NEW})) == ("ok", "eligible")
    return c


def verified_by_voice(lab) -> Caller:
    c = new_subject(lab)
    assert status(c.do("send_code", {"destination": SPOKEN})) == ("needs_confirmation", "read_back")
    assert status(c.do("send_code", {"destination": SPOKEN}, caller_text="yes that's right")) == ("ok", "code_sent")
    assert status(c.do("check_code", {"code": " ".join(lab.last_code())})) == ("ok", "verified")
    return c


@needs_db
def test_a_spoken_address_is_read_back_before_a_code_goes_anywhere(lab):
    c = new_subject(lab)
    r = c.do("send_code", {"destination": SPOKEN})
    assert status(r) == ("needs_confirmation", "read_back") and "J, A, Y" in r["say"]
    assert lab.store.messages() == []
    assert lab.one("select count(*) from challenges where tenant_id = {t}") == 0

    assert status(c.do("send_code", {"destination": SPOKEN}, caller_text="no, that's wrong")) != ("ok", "code_sent")
    assert lab.store.messages() == []
    assert lab.one("select count(*) from work_items where tenant_id = {t}") == 0


@needs_db
def test_a_confirmed_spoken_address_gets_the_code_and_a_manager_gets_the_address(lab):
    c = verified_by_voice(lab)
    assert [m["to"] for m in lab.store.messages()] == ["jay@northhaul.example"]
    assert lab.rows("select destination_source, destination_heard_status, status from challenges where tenant_id = {t}") == [
        {"destination_source": "self_asserted", "destination_heard_status": "confirmed", "status": "verified"}]
    # Verified for this call. Nothing is on file until a person says so.
    assert lab.rows("select contact_email, contact_source, status from subjects where tenant_id = {t} and external_key = %s", NEW) == [
        {"contact_email": None, "contact_source": None, "status": "new"}]
    assert lab.rows("select kind, required_role, status, call_id::text as call from work_items where tenant_id = {t}") == [
        {"kind": "review", "required_role": "manager", "status": "open", "call": c.id}]
    assert lab.one("select verified from calls where tenant_id = {t} and call_id = %s", c.id) is True


@needs_db
def test_as_shipped_a_caller_verified_by_voice_can_book_and_the_review_stays_open(lab):
    c = verified_by_voice(lab)
    p = c.pitch()
    assert status(c.book(LOAD, p["quote_version"])) == ("ok", "booked_dry_run")
    assert lab.one("select status from work_items where tenant_id = {t} and kind = 'review'") == "open"


@needs_db
def test_a_rules_file_can_hold_bookings_until_the_contact_is_vetted():
    def vet_first(doc):
        doc["policies"].append({"id": "vet_before_booking", "deny_when": {
            "tools": ["commit"], "when": "subject.has_contact == false", "reason": "contact_not_vetted"}})
    lab = Lab(patch=vet_first)
    try:
        c = verified_by_voice(lab)
        p = c.pitch()                                                   # the caller is verified and may hear items
        r = c.do("commit", {"load_id": LOAD, "quote_version": p["quote_version"]})
        assert status(r) == ("rejected", "contact_not_vetted")
        assert lab.one("select count(*) from holds where tenant_id = {t}") == 0
        assert lab.store.counters.get("book", 0) == 0
        assert lab.one("select count(*) from events where tenant_id = {t} and call_id = %s and reason = 'contact_not_vetted'", c.id) == 1

        known = Caller(lab, lab.verified_call(KNOWN))                   # a contact on file is not held up
        assert status(known.book(LOAD, known.pitch()["quote_version"])) == ("ok", "booked_dry_run")
    finally:
        lab.close()
