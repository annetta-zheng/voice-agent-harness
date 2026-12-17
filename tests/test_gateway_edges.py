"""The edges of the gateway and of the HTTP layer in front of it: an invocation id used for two
requests, an exception inside the engine, ids that are not ids, bodies that are too large, and
replies that carry only the fields a platform was promised."""

import dataclasses
import uuid

import pytest
from fastapi.testclient import TestClient

from chaos.run import invariants, live_lab, sales
from harness import app as http

from conftest import needs_db

LOAD = "DEMO-1001"
ENVELOPE = {"status", "reason", "say", "ask", "data", "next_actions", "stage", "quote_version"}


def status(reply: dict) -> tuple:
    return reply["status"], reply.get("reason")


def events(lab, type_: str) -> list[dict]:
    return lab.rows("select tool, invocation_key, result, reason, payload from events where tenant_id = {t} and type = %s order by seq", type_)


@pytest.fixture
def client(lab):
    http.state["engine"] = lab.engine
    try:
        yield TestClient(http.app)
    finally:
        http.state.pop("engine", None)


# -- one invocation id, one request ----------------------------------------------------------------------

@needs_db
def test_an_invocation_id_answers_only_the_request_it_was_first_used_for(lab):
    call = lab.verified_call()
    search = {"origin": "Dallas", "destination": "Memphis"}
    first = lab.tool(call, "find_items", search, invocation_id="tc_1")
    assert status(first) == ("ok", "match")
    assert lab.tool(call, "find_items", search, invocation_id="tc_1") == first          # the same request again: the stored reply
    # The same id on other arguments, or on another tool, is not that request. It gets no stored reply.
    other_args = lab.tool(call, "find_items", {"origin": "Dallas", "destination": "Atlanta"}, invocation_id="tc_1")
    other_tool = lab.tool(call, "get_state", {}, invocation_id="tc_1")
    assert status(other_args) == status(other_tool) == ("rejected", "invocation_id_reused")
    assert other_args["data"] == {} and other_tool["stage"] == "sales"
    refused = events(lab, "invocation_id_reused")
    assert [(e["tool"], e["result"], e["invocation_key"]) for e in refused] == [("find_items", "refused", None), ("get_state", "refused", None)]
    assert refused[1]["payload"] == {"invocation_id": "tc_1", "first_used_for": "find_items"}
    ledger = lab.rows("select tool, response from tool_invocations where tenant_id = {t} and invocation_key = 'id:tc_1'")
    assert len(ledger) == 1 and ledger[0]["tool"] == "find_items" and ledger[0]["response"] == first
    invariants(lab)


@needs_db
def test_a_yes_cannot_ride_on_the_id_of_the_read_back():
    """The read-back and the yes are two requests. A platform that sends the yes under the id of the
    read-back is told so, instead of being handed the read-back again as if nothing had been said."""
    lab = live_lab()
    try:
        c = sales(lab, source="live")
        version = c.pitch()["quote_version"]
        args = {"load_id": LOAD, "quote_version": version}
        assert status(lab.tool(c.id, "commit", args, invocation_id="tc_9")) == ("needs_confirmation", "read_back")
        assert status(lab.tool(c.id, "commit", {**args, "caller_confirmation": "yes"}, invocation_id="tc_9")) == ("rejected", "invocation_id_reused")
        assert lab.store.counters["book"] == 0
        assert status(lab.tool(c.id, "commit", {**args, "caller_confirmation": "yes"}, invocation_id="tc_10")) == ("ok", "booked")
        invariants(lab)
    finally:
        lab.close()


# -- an exception inside the engine ------------------------------------------------------------------------

def boom(*args, **kw):
    raise RuntimeError("the database went away: password=hunter2")


@needs_db
def test_an_exception_in_the_engine_is_journaled_and_marks_the_call(client, lab, monkeypatch):
    call = client.post("/v1/calls").json()["call_id"]
    monkeypatch.setattr(lab.engine, "_attempt", boom)
    r = client.post(f"/v1/calls/{call}/tools/get_state").json()
    assert status(r) == ("failed", "engine_error") and r["say"] and "database" not in r["say"]
    monkeypatch.undo()
    http.state["engine"] = lab.engine
    seen = events(lab, "engine_error")
    assert [(e["tool"], e["result"], e["reason"]) for e in seen] == [("get_state", "error", "RuntimeError")]
    assert "hunter2" not in str(seen[0]["payload"])          # the message stays in the process log
    ended = client.post(f"/v1/calls/{call}/end").json()
    assert ended == {"status": "closed", "outcome": "not_verified", "had_system_failure": True}
    invariants(lab)


@needs_db
def test_an_exception_on_a_call_that_does_not_exist_is_still_a_sentence(client, lab, monkeypatch):
    monkeypatch.setattr(lab.engine, "_attempt", boom)
    before = lab.one("select count(*) from events where tenant_id = {t}")
    for call in (str(uuid.uuid4()), "not-a-call-id"):
        r = client.post(f"/v1/calls/{call}/tools/get_state")
        assert r.status_code == 200 and status(r.json()) == ("failed", "engine_error")
    assert lab.one("select count(*) from events where tenant_id = {t}") == before


@needs_db
def test_a_journal_that_cannot_be_written_is_still_a_sentence(client, lab, monkeypatch):
    call = client.post("/v1/calls").json()["call_id"]
    monkeypatch.setattr(lab.engine, "call_tool", boom)
    monkeypatch.setattr(lab.engine, "failed", boom)
    r = client.post(f"/v1/calls/{call}/tools/get_state")
    assert r.status_code == 200 and status(r.json()) == ("failed", "engine_error") and set(r.json()) == ENVELOPE


# -- what the adapter got wrong is a 4xx, never a 500 --------------------------------------------------------

@needs_db
@pytest.mark.parametrize("call_id", ["-" * 36, "g" * 8 + "-0000-4000-8000-000000000001", "12345678-1234-1234-1234-1234567890a-", "1234"])
def test_a_call_id_that_is_not_a_uuid_is_a_422_at_start(client, call_id):
    r = client.post("/v1/calls", json={"call_id": call_id})
    assert r.status_code == 422, r.text


@needs_db
def test_ending_a_call_that_does_not_exist_is_a_404(client):
    for call in (str(uuid.uuid4()), "not-a-call-id", "-" * 36):
        r = client.post(f"/v1/calls/{call}/end")
        assert r.status_code == 404 and r.json() == {"detail": "call_not_found"}


@needs_db
def test_bodies_have_a_size(client, lab):
    call = client.post("/v1/calls").json()["call_id"]
    assert client.post(f"/v1/calls/{call}/tools/get_state", json={"args": {"note": "x" * 20_000}}).status_code == 422
    assert client.post(f"/v1/calls/{call}/tools/get_state", json={"args": {f"k{i}": i for i in range(200)}}).status_code == 422
    assert client.post(f"/v1/calls/{call}/tools/{'t' * 101}").status_code == 422
    assert client.post(f"/v1/calls/{call}/end", json={"transcript": "x" * 200_001}).status_code == 422
    assert lab.one("select count(*) from tool_invocations where tenant_id = {t}") == 0          # none of it reached the engine
    assert client.post(f"/v1/calls/{call}/tools/get_state", json={"args": {}}).status_code == 200
    assert client.post(f"/v1/calls/{call}/end", json={"transcript": "x" * 200_000}).status_code == 200


# -- replies carry the promised fields and nothing else ---------------------------------------------------

@needs_db
def test_a_field_the_engine_grows_does_not_reach_the_platform_by_accident(client, lab, monkeypatch):
    call = client.post("/v1/calls").json()["call_id"]
    real_start, real_tool, real_end = lab.engine.start_call, lab.engine.call_tool, lab.engine.end_call
    monkeypatch.setattr(lab.engine, "start_call", lambda *a, **k: {**real_start(*a, **k), "subject_row": {"limit_price": 1}})
    monkeypatch.setattr(lab.engine, "call_tool", lambda *a, **k: {**real_tool(*a, **k), "debug": {"limit_price": 1}})
    monkeypatch.setattr(lab.engine, "end_call", lambda *a, **k: {**real_end(*a, **k), "call_row": {"limit_price": 1}})
    assert set(client.post("/v1/calls").json()) == {"call_id", "mode", "stage", "next_actions"}
    assert set(client.post(f"/v1/calls/{call}/tools/get_state").json()) == ENVELOPE
    assert client.post(f"/v1/calls/{call}/end").json() == {"status": "closed", "outcome": "not_verified", "had_system_failure": False}


@needs_db
def test_a_call_with_a_booking_in_flight_says_so_when_ended(client):
    """`deferred` is the other shape an end can have; it carries why and no outcome."""
    lab = live_lab()
    try:
        http.state["engine"] = lab.engine
        from harness import faults
        c = sales(lab, source="live")
        args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
        c.do("commit", args)
        faults.arm("F2")
        with pytest.raises(faults.SimulatedCrash):
            c.do("commit", {**args, "caller_confirmation": "yes"})
        faults.clear()
        assert client.post(f"/v1/calls/{c.id}/end").json() == {"status": "deferred", "why": "a booking request is in flight"}
    finally:
        faults.clear()
        lab.close()


# -- the schema of the API is for holders of the key --------------------------------------------------------

@needs_db
def test_the_api_schema_needs_the_key_and_there_is_no_open_docs_page(client, lab):
    assert client.get("/docs").status_code == 404 and client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 200          # no key configured: a local stack
    lab.engine.cfg = dataclasses.replace(lab.engine.cfg, api_key="s3cret-for-this-test")
    assert client.get("/openapi.json").status_code == 401
    schema = client.get("/openapi.json", headers={"Authorization": "Bearer s3cret-for-this-test"})
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert set(paths) == {"/healthz", "/v1/agent", "/v1/calls", "/v1/calls/{call_id}/tools/{tool}", "/v1/calls/{call_id}/end"}
    for path, methods in paths.items():          # every endpoint declares what it returns
        for method, spec in methods.items():
            assert "$ref" in str(spec["responses"]["200"]["content"]["application/json"]["schema"]), (method, path)
