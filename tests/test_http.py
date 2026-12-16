"""The four endpoints a platform talks to, with the real engine behind them."""

import dataclasses
import types
import uuid

import pytest
from fastapi.testclient import TestClient

from chaos.lab import Lab
from harness import app as http
from harness.envelope import STATUSES

ENVELOPE = {"status", "reason", "say", "ask", "data", "next_actions", "stage", "quote_version"}


@pytest.fixture
def client(lab):
    http.state["engine"] = lab.engine
    try:
        yield TestClient(http.app)
    finally:
        http.state.pop("engine", None)


def tool(client, call_id, name, **body):
    r = client.post(f"/v1/calls/{call_id}/tools/{name}", json=body or None)
    assert r.status_code == 200, r.text
    assert set(r.json()) == ENVELOPE and r.json()["status"] in STATUSES
    return r.json()


def test_health_and_agent_config(client, lab):
    assert client.get("/healthz").json() == {"ok": True, "rules_version": lab.rules.version}
    agent = client.get("/v1/agent").json()
    assert agent["domain"] == "sales" and set(agent["envelope"]) == ENVELOPE
    by_name = {t["name"]: t for t in agent["tools"]}
    assert set(by_name) == set(lab.rules.tools)
    # A tool that waits for the caller's yes is given the argument that carries it.
    assert "caller_confirmation" in by_name["commit"]["input"]["properties"]
    assert "caller_confirmation" not in by_name["find_items"]["input"].get("properties", {})


def test_a_call_from_start_to_end(client, lab):
    started = client.post("/v1/calls").json()
    call = started["call_id"]
    assert started["mode"] == "dry_run" and started["stage"] == "verify"
    assert tool(client, call, "find_items", args={"origin": "Dallas"})["reason"] == "not_available_in_stage"
    assert tool(client, call, "verify_subject", args={"identifier": "nine nine oh, double zero, one"}, turn=1)["status"] == "ok"
    assert tool(client, call, "send_code", turn=2)["reason"] == "code_sent"
    done = tool(client, call, "check_code", args={"code": " ".join(lab.last_code())}, turn=3)
    assert (done["reason"], done["stage"]) == ("verified", "sales")
    assert tool(client, call, "find_items", args={"origin": "Dallas", "destination": "Memphis"}, turn=4)["reason"] == "match"
    first = client.post(f"/v1/calls/{call}/end", json={"reason": "caller hung up"}).json()
    again = client.post(f"/v1/calls/{call}/end").json()
    assert first == again == {"status": "closed", "outcome": "no_deal", "had_system_failure": False}
    assert tool(client, call, "get_state")["reason"] == "call_ended"


def test_refusals_are_envelopes_not_http_errors(client):
    call = client.post("/v1/calls", json={"source": "test"}).json()["call_id"]
    assert tool(client, str(uuid.uuid4()), "get_state")["reason"] == "call_not_found"
    assert tool(client, "not-a-call-id", "get_state")["reason"] == "call_not_found"
    assert tool(client, call, "read_the_hidden_limit")["reason"] == "unknown_tool"
    assert tool(client, call, "verify_subject", args={"identifier": "990001", "role": "admin"})["reason"] == "bad_input"


def test_what_the_adapter_got_wrong_is_an_http_error(client):
    assert client.post("/v1/calls", json={"source": "vip"}).status_code == 422
    assert client.post("/v1/calls", json={"call_id": "1234"}).status_code == 422
    call = client.post("/v1/calls").json()["call_id"]
    assert client.post(f"/v1/calls/{call}/tools/get_state", json={"confidence": 7}).status_code == 422
    assert client.post(f"/v1/calls/{call}/tools/get_state", json={"args": "not an object"}).status_code == 422


def test_a_start_reported_twice_is_one_call_and_an_id_of_another_tenant_is_refused(client):
    mine = str(uuid.uuid4())
    a = client.post("/v1/calls", json={"source": "live", "call_id": mine}).json()
    b = client.post("/v1/calls", json={"source": "live", "call_id": mine}).json()
    assert a == b and a["call_id"] == mine
    other = Lab()
    try:
        theirs = other.call()
        r = client.post("/v1/calls", json={"call_id": theirs})
        assert (r.status_code, r.json()["detail"]) == (409, "call_id_in_use")
    finally:
        other.close()


def test_a_crash_in_the_engine_is_still_a_sentence_for_the_caller(client, lab, monkeypatch):
    call = client.post("/v1/calls").json()["call_id"]

    def boom(*args, **kw):
        raise RuntimeError("the database went away")
    monkeypatch.setattr(lab.engine, "call_tool", boom)
    r = tool(client, call, "get_state")
    assert (r["status"], r["reason"]) == ("failed", "engine_error") and r["say"]
    assert "database" not in r["say"]


def test_bearer_token_when_one_is_set(client, lab):
    lab.engine.cfg = dataclasses.replace(lab.engine.cfg, api_key="s3cret-for-this-test")
    assert client.get("/v1/agent").status_code == 401
    assert client.post("/v1/calls", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/v1/calls", headers={"Authorization": "s3cret-for-this-test"}).status_code == 401
    ok = client.post("/v1/calls", headers={"Authorization": "Bearer s3cret-for-this-test"})
    assert ok.status_code == 200 and ok.json()["call_id"]
    assert client.get("/healthz").status_code == 200           # the health check carries no secret


def test_the_process_builds_its_engine_at_start_and_closes_it_at_stop(monkeypatch):
    closed = []
    fake = types.SimpleNamespace(db=types.SimpleNamespace(close=lambda: closed.append(True)))
    monkeypatch.setattr(http, "build_engine", lambda: fake)
    with TestClient(http.app):
        assert http.state["engine"] is fake
    assert closed == [True] and "engine" not in http.state
