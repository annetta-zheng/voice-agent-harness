"""A mock system of record with fault injection. It plays three outside parties:

    the system of record   POST /{collection}/search   GET /{collection}/{id}
                           POST /{collection}/{id}/book   POST /{collection}/match
    the registry           GET /registry/{number}
    the mail provider      POST /mailbox   GET /mailbox   DELETE /mailbox

Faults are queued with POST /_faults (or `inject` in process) and consumed one per matching request:

    timeout     no reply                          (read, search, registry, book, mailbox)
    error       HTTP 500
    partial     a record with fields missing      (read, search)
    lost_reply  the booking happens, no reply     (book)
    refuse      an explicit refusal, HTTP 409     (book)
    delay       reply after delay_ms

`RecordStore` is the logic; `LocalRecord` and `LocalMailbox` call it in process for tests and the
chaos run; mock/app.py serves the same store over HTTP for docker compose."""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from harness.ports import DeliveryError, RecordTimeout

ID_FIELDS = ("id", "load_id", "slot_id", "offer_id", "patient_id")
RELATIVE = re.compile(r"^D\+(\d+)T(\d\d:\d\d)$")


def absolute(value):
    """Sample data says 'D+2T08:00' for "the day after tomorrow at eight", so a demo never goes stale."""
    if isinstance(value, str) and (m := RELATIVE.match(value)):
        return f"{(date.today() + timedelta(days=int(m.group(1)))).isoformat()}T{m.group(2)}"
    return value


class Timeout(Exception):
    pass


class RecordStore:
    def __init__(self, data: dict | None = None):
        self.lock = threading.RLock()
        self.load(data or {})

    def load(self, data: dict) -> None:
        with self.lock:
            self.registry = copy.deepcopy(data.get("registry", {}))
            self.collections = {name: {self._id(r): {k: absolute(v) for k, v in copy.deepcopy(r).items()} for r in rows}
                                for name, rows in data.get("collections", {}).items()}
            self.mailbox: list[dict] = []
            self.mail_keys: set[str] = set()
            self.faults: list[dict] = []
            self.counters = {"search": 0, "read": 0, "book": 0, "registry": 0, "match": 0, "mailbox": 0,
                             "book_applied": 0, "mail_duplicates": 0}
            self.booking_seq = 1000

    @staticmethod
    def from_file(path: str | Path) -> "RecordStore":
        return RecordStore(json.loads(Path(path).read_text()))

    @staticmethod
    def _id(record: dict) -> str:
        return str(next(record[k] for k in ID_FIELDS if k in record))

    # -- faults ---------------------------------------------------------------------------------
    def inject(self, op: str, mode: str, count: int = 1, delay_ms: int = 0) -> None:
        with self.lock:
            self.faults.append({"op": op, "mode": mode, "count": count, "delay_ms": delay_ms})

    def clear_faults(self) -> None:
        with self.lock:
            self.faults.clear()

    def _fault(self, op: str) -> dict | None:
        with self.lock:
            self.counters[op] += 1
            for f in self.faults:
                if f["op"] == op and f["count"] > 0:
                    f["count"] -= 1
                    return dict(f)
        return None

    # -- the three parties ----------------------------------------------------------------------
    def handle(self, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, object]:
        """Returns (status, body). Raises Timeout when a fault says the reply never comes."""
        parts = [p for p in path.split("?")[0].split("/") if p]
        body = body or {}
        if parts == ["_faults"]:
            if method == "DELETE":
                self.clear_faults()
            else:
                self.inject(body["op"], body["mode"], int(body.get("count", 1)), int(body.get("delay_ms", 0)))
            return 200, {"faults": self.faults}
        if parts == ["_reset"] and method == "POST":
            self.load(body)
            return 200, {"ok": True}
        if parts == ["mailbox"]:
            return self._mailbox(method, body, headers or {}, path)
        if len(parts) == 2 and parts[0] == "registry" and method == "GET":
            return self._guarded("registry", lambda f: self._registry(parts[1]))
        if len(parts) == 2 and parts[1] == "search" and method == "POST":
            return self._guarded("search", lambda f: self._search(parts[0], body, f))
        if len(parts) == 2 and parts[1] == "match" and method == "POST":
            return self._guarded("match", lambda f: self._match(parts[0], body))
        if len(parts) == 2 and method == "GET":
            return self._guarded("read", lambda f: self._read(parts[0], parts[1], f))
        if len(parts) == 3 and parts[2] == "book" and method == "POST":
            return self._book(parts[0], parts[1], body, headers or {})
        return 404, {"error": "not_found"}

    def _guarded(self, op: str, fn) -> tuple[int, object]:
        f = self._fault(op)
        if f:
            if f["delay_ms"]:
                time.sleep(f["delay_ms"] / 1000)
            if f["mode"] == "timeout":
                raise Timeout(op)
            if f["mode"] == "error":
                return 500, {"error": "injected"}
        return fn(f)

    def _registry(self, number: str):
        with self.lock:
            entry = self.registry.get(number)
        return (200, dict(entry)) if entry else (404, {"error": "not_found"})

    @staticmethod
    def _public(record: dict, partial: bool) -> dict:
        if partial:                       # half a record: the id and little else
            return {k: v for k, v in record.items() if k in ID_FIELDS or k == "status"}
        return dict(record)

    def _search(self, collection: str, filters: dict, fault: dict | None):
        with self.lock:
            rows = [dict(r) for r in self.collections.get(collection, {}).values()]
        out = []
        for r in rows:
            if r.get("status", "open") != "open":
                continue
            starts = str(next((r[k] for k in ("pickup_at", "starts_at", "check_in") if k in r), ""))[:10]
            ok = True
            for key, want in filters.items():
                if want in (None, ""):
                    continue
                if key.endswith("_date"):
                    ok = starts == want
                elif key == "earliest":
                    ok = starts >= want
                elif key == "latest":
                    ok = starts <= want
                elif key in r:
                    have = r[key]
                    ok = str(want).casefold() in str(have).casefold() if isinstance(have, str) else have == want
                if not ok:
                    break
            if ok:
                out.append(r)
        out.sort(key=lambda r: str(next((r[k] for k in ("pickup_at", "starts_at", "check_in") if k in r), "")))
        partial = bool(fault and fault["mode"] == "partial")
        return 200, {"items": [self._public(r, partial and i == 0) for i, r in enumerate(out)]}

    def _match(self, collection: str, fields: dict):
        with self.lock:
            rows = [dict(r) for r in self.collections.get(collection, {}).values()]
        found = [r for r in rows if all(str(r.get(k, "")).casefold() == str(v).casefold() for k, v in fields.items())]
        return (200, found[0]) if len(found) == 1 else (404, {"error": "not_found"})

    def _read(self, collection: str, ident: str, fault: dict | None):
        with self.lock:
            record = self.collections.get(collection, {}).get(ident)
            if record is None:
                return 404, {"error": "not_found"}
            return 200, self._public(record, bool(fault and fault["mode"] == "partial"))

    def _book(self, collection: str, ident: str, body: dict, headers: dict):
        f = self._fault("book")
        if f and f["delay_ms"]:
            time.sleep(f["delay_ms"] / 1000)
        if f and f["mode"] == "timeout":
            raise Timeout("book")             # the request never arrived
        if f and f["mode"] == "error":
            return 500, {"error": "injected"}
        if f and f["mode"] == "refuse":
            return 409, {"status": "refused", "reason": "refused_by_record"}
        key = headers.get("Idempotency-Key") or headers.get("idempotency-key") or body.get("key")
        with self.lock:
            record = self.collections.get(collection, {}).get(ident)
            if record is None:
                return 404, {"status": "refused", "reason": "not_found"}
            if record.get("booked_key"):
                if record["booked_key"] == key:      # the same request again: the same answer
                    reply = (200, {"status": "booked", "ref": record["booking_ref"]})
                else:
                    return 409, {"status": "refused", "reason": "already_booked"}
            else:
                self.booking_seq += 1
                record.update(status="booked", booked_key=key, booking_ref=f"BK-{self.booking_seq}",
                              booked_price=body.get("price"), booked_by=body.get("subject"))
                self.counters["book_applied"] += 1
                reply = (200, {"status": "booked", "ref": record["booking_ref"]})
        if f and f["mode"] == "lost_reply":
            raise Timeout("book")             # booked, and the reply is lost
        return reply

    def _mailbox(self, method: str, body: dict, headers: dict, path: str):
        if method == "GET":
            to = path.split("to=")[1] if "to=" in path else None
            with self.lock:
                return 200, {"messages": [m for m in self.mailbox if to in (None, m["to"])]}
        if method == "DELETE":
            with self.lock:
                self.mailbox.clear()
                self.mail_keys.clear()
            return 200, {"ok": True}
        f = self._fault("mailbox")
        if f and f["mode"] in ("timeout", "error"):
            if f["mode"] == "timeout":
                raise Timeout("mailbox")
            return 500, {"error": "injected"}
        key = headers.get("Idempotency-Key") or body.get("key")
        with self.lock:
            if key and key in self.mail_keys:     # the provider drops a duplicate by its key
                self.counters["mail_duplicates"] += 1
                return 200, {"duplicate": True}
            if key:
                self.mail_keys.add(key)
            self.mailbox.append({"to": body.get("to"), "subject": body.get("subject"), "text": body.get("text"), "key": key})
        return 200, {"duplicate": False}

    # -- helpers for tests ------------------------------------------------------------------------
    def record(self, collection: str, ident: str) -> dict:
        with self.lock:
            return dict(self.collections[collection][ident])

    def update(self, collection: str, ident: str, **fields) -> None:
        with self.lock:
            self.collections[collection][ident].update(fields)

    def remove(self, collection: str, ident: str) -> None:
        with self.lock:
            self.collections[collection].pop(ident, None)

    def messages(self, to: str | None = None) -> list[dict]:
        with self.lock:
            return [dict(m) for m in self.mailbox if to in (None, m["to"])]


class LocalRecord:
    """The Record port, in process."""

    def __init__(self, store: RecordStore):
        self.store = store

    def request(self, method, path, json=None, timeout=3.0, headers=None):
        try:
            return self.store.handle(method, path, json, headers)
        except Timeout as exc:
            raise RecordTimeout(str(exc)) from None


class LocalMailbox:
    """The Mailbox port, in process."""

    def __init__(self, store: RecordStore):
        self.store = store

    def deliver(self, to, subject, text, key):
        try:
            status, _ = self.store.handle("POST", "/mailbox", {"to": to, "subject": subject, "text": text, "key": key},
                                          {"Idempotency-Key": key})
        except Timeout as exc:
            raise DeliveryError(str(exc)) from None
        if status >= 300:
            raise DeliveryError(f"mailbox answered {status}")
