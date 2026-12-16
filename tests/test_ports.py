"""The seams to the outside, over HTTP: what counts as an answer, a timeout, a failure."""

import httpx
import pytest

from harness.ports import (DeliveryError, HttpMailbox, HttpRecord, RecordError, RecordTimeout, auth_headers,
                           read_with_retry)


def record(handler) -> HttpRecord:
    rec = HttpRecord("http://record.example/")
    rec.client = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://record.example")
    return rec


def test_record_answers_are_status_and_body():
    rec = record(lambda req: httpx.Response(200, json={"path": req.url.path, "key": req.headers.get("idempotency-key")}))
    assert rec.request("POST", "/loads/DEMO-1/book", json={"price": 1}, headers={"Idempotency-Key": "h1"}) == \
        (200, {"path": "/loads/DEMO-1/book", "key": "h1"})
    rec = record(lambda req: httpx.Response(502, text="<html>bad gateway</html>"))
    assert rec.request("GET", "/loads/DEMO-1") == (502, None)        # not JSON: a status and no body


def test_record_silence_and_breakage_are_told_apart():
    def slow(req):
        raise httpx.ReadTimeout("no reply", request=req)

    def down(req):
        raise httpx.ConnectError("refused", request=req)
    with pytest.raises(RecordTimeout):
        record(slow).request("GET", "/loads/DEMO-1")
    with pytest.raises(RecordError) as caught:
        record(down).request("GET", "/loads/DEMO-1")
    assert not isinstance(caught.value, RecordTimeout)


def test_reads_are_retried_inside_a_budget():
    replies = iter([httpx.Response(500), httpx.Response(503), httpx.Response(200, json={"ok": True})])
    seen = []

    def flaky(req):
        seen.append(req.url.path)
        return next(replies)
    assert read_with_retry(record(flaky), "GET", "/loads/DEMO-1", None, timeout=1.0, budget=2.0) == (200, {"ok": True})
    assert len(seen) == 3
    seen.clear()
    with pytest.raises(RecordError, match="answered 500"):
        read_with_retry(record(lambda req: seen.append(1) or httpx.Response(500)), "GET", "/x", None, timeout=1.0, budget=2.0)
    assert len(seen) == 3                                            # three tries, then a person
    seen.clear()
    with pytest.raises(RecordError):
        read_with_retry(record(lambda req: seen.append(1) or httpx.Response(500)), "GET", "/x", None, timeout=1.0, budget=0.01)
    assert len(seen) == 1                                            # no budget left: no second try
    # A refusal is an answer, not a failure: it is not retried.
    assert read_with_retry(record(lambda req: httpx.Response(404, json={"error": "not_found"})), "GET", "/x", None, 1.0, 2.0)[0] == 404


def mailbox(handler) -> HttpMailbox:
    box = HttpMailbox("http://mail.example/hook")
    box.client = httpx.Client(transport=httpx.MockTransport(handler))
    return box


def test_mailbox_sends_one_message_with_its_key(monkeypatch):
    got = {}

    def accept(req):
        got.update(headers=dict(req.headers), body=req.read())
        return httpx.Response(202)
    monkeypatch.delenv("MAILBOX_API_KEY", raising=False)
    mailbox(accept).deliver("ops@demo.example", "Your code", "Code 123456", "code:abc")
    assert got["headers"]["idempotency-key"] == "code:abc" and "authorization" not in got["headers"]
    assert b'"to":"ops@demo.example"' in got["body"].replace(b" ", b"")
    monkeypatch.setenv("MAILBOX_API_KEY", "tok-for-this-test")
    mailbox(accept).deliver("ops@demo.example", "s", "t", "k2")
    assert got["headers"]["authorization"] == "Bearer tok-for-this-test"


def test_mailbox_failures_are_delivery_errors():
    def down(req):
        raise httpx.ConnectError("refused", request=req)
    with pytest.raises(DeliveryError, match="answered 500"):
        mailbox(lambda req: httpx.Response(500)).deliver("a@b.example", "s", "t", "k")
    with pytest.raises(DeliveryError):
        mailbox(down).deliver("a@b.example", "s", "t", "k")


def test_a_secret_is_named_in_the_rules_and_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("RECORD_API_KEY", "abc")
    assert auth_headers({"auth": "RECORD_API_KEY"}) == {"Authorization": "Bearer abc"}
    assert auth_headers({"auth": "NOT_SET_ANYWHERE"}) == {} and auth_headers({}) == {}
