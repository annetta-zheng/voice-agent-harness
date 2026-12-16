"""The mock system of record over HTTP: the same store the chaos run uses in process."""

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def mock(monkeypatch):
    monkeypatch.setenv("MOCK_DATA", "examples/sales/records.json, examples/clinic/records.json")
    monkeypatch.setenv("MOCK_TIMEOUT_SECONDS", "0")
    import mock.app as module
    module = importlib.reload(module)
    return TestClient(module.app), module.store


def test_data_files_are_merged(mock):
    client, store = mock
    assert client.get("/healthz").json() == {"ok": True}
    assert "loads" in store.collections and len(store.collections) >= 2
    assert client.get("/registry/990001").status_code == 200
    assert client.get("/registry/000000").status_code == 404
    assert client.get("/nothing/here/at/all").json() == {"error": "not_found"}


def test_search_read_and_book_once(mock):
    client, store = mock
    found = client.post("/loads/search", json={"origin": "Dallas"}).json()["items"]
    assert found and all("Dallas" in r["origin"] for r in found)
    ref = found[0]["load_id"]
    assert client.get(f"/loads/{ref}?fresh=1").json()["status"] == "open"
    first = client.post(f"/loads/{ref}/book", json={"price": 1900}, headers={"Idempotency-Key": "hold-1"})
    again = client.post(f"/loads/{ref}/book", json={"price": 1900}, headers={"Idempotency-Key": "hold-1"})
    other = client.post(f"/loads/{ref}/book", json={"price": 2000}, headers={"Idempotency-Key": "hold-2"})
    assert first.json() == again.json() and first.json()["status"] == "booked"
    assert (other.status_code, other.json()["reason"]) == (409, "already_booked")
    assert store.counters["book_applied"] == 1
    assert client.post("/loads/NOPE/book", json={}).status_code == 404
    assert ref not in [r["load_id"] for r in client.post("/loads/search", json={"origin": "Dallas"}).json()["items"]]


def test_faults_are_set_and_cleared_over_http(mock):
    client, store = mock
    assert client.post("/_faults", json={"op": "read", "mode": "error", "count": 1}).status_code == 200
    assert client.get("/loads/DEMO-1001").status_code == 500
    assert client.get("/loads/DEMO-1001").status_code == 200
    client.post("/_faults", json={"op": "read", "mode": "timeout", "count": 1})
    assert client.get("/loads/DEMO-1001").status_code == 504         # the reply that never came
    client.post("/_faults", json={"op": "read", "mode": "partial", "count": 5})
    assert set(client.get("/loads/DEMO-1001").json()) <= {"load_id", "status"}
    assert client.request("DELETE", "/_faults").json() == {"faults": []}
    assert "origin" in client.get("/loads/DEMO-1001").json()
    client.post("/_faults", json={"op": "book", "mode": "lost_reply"})
    assert client.post("/loads/DEMO-1001/book", json={}, headers={"Idempotency-Key": "h"}).status_code == 504
    assert store.record("loads", "DEMO-1001")["status"] == "booked"   # booked, and nobody was told
    client.post("/_faults", json={"op": "book", "mode": "refuse"})
    assert client.post("/loads/DEMO-1002/book", json={}).json()["reason"] == "refused_by_record"


def test_the_mailbox_drops_a_repeat_by_its_key(mock):
    client, store = mock
    msg = {"to": "ops@demo.example", "subject": "s", "text": "t", "key": "k1"}
    assert client.post("/mailbox", json=msg).json() == {"duplicate": False}
    assert client.post("/mailbox", json=msg, headers={"Idempotency-Key": "k1"}).json() == {"duplicate": True}
    assert len(client.get("/mailbox?to=ops@demo.example").json()["messages"]) == 1
    assert client.get("/mailbox?to=nobody@demo.example").json()["messages"] == []
    client.post("/_faults", json={"op": "mailbox", "mode": "error"})
    assert client.post("/mailbox", json={**msg, "key": "k2"}).status_code == 500
    assert client.request("DELETE", "/mailbox").json() == {"ok": True}
    assert client.get("/mailbox").json()["messages"] == []
    assert client.post("/_reset", json={"registry": {}, "collections": {}}).json() == {"ok": True}
    assert store.collections == {} or all(not v for v in store.collections.values())
