"""The seams to the outside. Each is a small interface with one real implementation over HTTP
and one in-process implementation for tests and the chaos run.

    Record   the system of record: reads, and the one irreversible commit
    Mailbox  outbound messages: one-time codes (sent synchronously) and notices (through the outbox)

A new integration implements one of these. Rules, engine and schema do not change."""

from __future__ import annotations

import os
import time
from typing import Protocol

import httpx


class RecordError(Exception):
    """The system of record answered with something that is not an answer."""


class RecordTimeout(RecordError):
    """No reply in time. For a read this is a retry; for a commit it is an unknown outcome."""


class DeliveryError(Exception):
    pass


class Record(Protocol):
    def request(self, method: str, path: str, json: dict | None = None, timeout: float = 3.0,
                headers: dict | None = None) -> tuple[int, object]: ...


class _Timed:
    def __init__(self, record: Record, seconds: float):
        self.record, self.seconds = record, seconds

    def request(self, method, path, json=None, timeout=None, headers=None):
        return self.record.request(method, path, json=json, timeout=self.seconds if timeout is None else timeout, headers=headers)


def timed(record: Record, target: dict) -> Record:
    """The record as a rules file's function gets it: `timeout_ms` on its line is the timeout of
    every request the function makes without one of its own."""
    return _Timed(record, target["timeout_ms"] / 1000) if "timeout_ms" in target else record


class Mailbox(Protocol):
    def deliver(self, to: str, subject: str, text: str, key: str) -> None: ...


class HttpRecord:
    def __init__(self, base_url: str):
        self.client = httpx.Client(base_url=base_url.rstrip("/"))

    def request(self, method, path, json=None, timeout=3.0, headers=None):
        try:
            r = self.client.request(method, path, json=json, timeout=timeout, headers=headers)
        except httpx.TimeoutException as exc:
            raise RecordTimeout(str(exc)) from None
        except httpx.HTTPError as exc:
            raise RecordError(str(exc)) from None
        try:
            body = r.json()
        except ValueError:
            body = None
        return r.status_code, body


class HttpMailbox:
    """A webhook that sends one message. MAILBOX_API_KEY, when set, is presented as a bearer token.
    The Idempotency-Key lets the receiver drop a repeat: the outbox delivers at least once."""

    def __init__(self, url: str):
        self.url = url
        self.client = httpx.Client()

    def deliver(self, to, subject, text, key):
        try:
            r = self.client.post(self.url, json={"to": to, "subject": subject, "text": text, "key": key},
                                 headers={"Idempotency-Key": key, **auth_headers({"auth": "MAILBOX_API_KEY"})}, timeout=5.0)
        except httpx.HTTPError as exc:
            raise DeliveryError(str(exc)) from None
        if r.status_code >= 300:
            raise DeliveryError(f"mailbox answered {r.status_code}")


def auth_headers(target: dict) -> dict:
    """`auth: NAME` in the rules file names an environment variable; the secret never is in the file."""
    token = os.environ.get(target.get("auth", ""), "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def read_with_retry(record: Record, method: str, path: str, json: dict | None, timeout: float,
                    budget: float, headers: dict | None = None) -> tuple[int, object]:
    """Reads are retried inside a budget. Never used for the commit."""
    started = time.monotonic()
    attempt = 0
    while True:
        attempt += 1
        left = budget - (time.monotonic() - started)
        try:
            status, body = record.request(method, path, json=json, timeout=max(0.05, min(timeout, left)), headers=headers)
            if status < 500:
                return status, body
            error: RecordError = RecordError(f"{method} {path} answered {status}")
        except RecordError as exc:
            error = exc
        if attempt >= 3 or budget - (time.monotonic() - started) <= 0.05:
            raise error
        time.sleep(min(0.05 * attempt, max(0.0, budget - (time.monotonic() - started))))
